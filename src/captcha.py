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
    """hCaptcha 是否仍在显示。

    注意：hCaptcha 通过后 challenge iframe 可能以 display:none 形式留在 DOM，
    只看 frame 是否存在会误判为「仍存在」；这里要求 challenge iframe 同时可见。
    """
    if find_hcaptcha_frame(page) is None:
        return False
    return _hcaptcha_visible_box(page) is not None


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


def _detect_grid_layout(img) -> dict | None:
    """检测 hCaptcha「示例图 + 网格多选」布局。

    返回 {"example": (x0,y0,x1,y1), "boxes": [(x0,y0,x1,y1),...], "cols": n}，
    坐标均相对传入的裁剪图。识别不到返回 None。
    """
    import numpy as np

    arr = np.array(img.convert("RGB")).astype(int)
    H, W = arr.shape[:2]
    R, G, B = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]

    # 浅色/白色间隙：低饱和 + 较亮。阈值放宽以兼容 hCaptcha 淡入动画时被整体压暗的截图
    mx = np.maximum(np.maximum(R, G), B)
    mn = np.minimum(np.minimum(R, G), B)
    white = ((mx - mn) < 35) & (((R + G + B) / 3) > 170)
    # 卡片范围：crop 是 iframe box 四周留 10px，内缩 8px 即卡片内部（不依赖亮度检测）
    inset = min(8, W // 20)
    cx0, cx1 = inset, W - 1 - inset

    # 青色横幅：取顶部第一段连续青色行（避免把底部青色「检查」按钮也算进横幅）
    teal = (R < 100) & (G > 90) & (G < 200) & (B > 100) & (B < 210) & (abs(G - B) < 45)
    teal_row = teal[:, cx0:cx1 + 1].mean(axis=1)
    banner = None
    start = None
    for y, is_teal in enumerate(teal_row > 0.25):
        if is_teal and start is None:
            start = y
        elif not is_teal and start is not None:
            if y - start >= 30 and start < H * 0.35:
                banner = (start, y - 1)
                break
            start = None
    if banner is None:
        return None
    by0, by1 = banner

    # 示例图：横幅区域内非青色、非白色的大块（位于右侧）
    banner = arr[by0:by1 + 1, cx0:cx1 + 1]
    bR, bG, bB = banner[:, :, 0], banner[:, :, 1], banner[:, :, 2]
    b_teal = (bR < 100) & (bG > 90) & (bG < 200) & (bB > 100) & (bB < 210) & (abs(bG - bB) < 45)
    b_white = (bR > 205) & (bG > 205) & (bB > 205)
    photo = (~b_teal) & (~b_white)
    photo_col = photo.mean(axis=0)
    ex_cols = np.where(photo_col > 0.55)[0]
    ex_box = None
    if len(ex_cols) > 40:
        splits = np.split(ex_cols, np.where(np.diff(ex_cols) > 3)[0] + 1)
        block = max(splits, key=len)
        ex_x0, ex_x1 = int(block.min()), int(block.max())
        sub = photo[:, ex_x0:ex_x1 + 1]
        ex_rows = np.where(sub.mean(axis=1) > 0.55)[0]
        if len(ex_rows) > 40:
            ex_box = (cx0 + ex_x0, by0 + int(ex_rows.min()), cx0 + ex_x1, by0 + int(ex_rows.max()))

    # 网格区域：横幅下方，卡片内部；用白色间隙切分行列
    gy_start = by1 + 3
    region = white[gy_start:, cx0:cx1 + 1]
    row_gap = region.mean(axis=1) > 0.88
    col_gap = region.mean(axis=0) > 0.88

    def segs(gap, min_len=55, max_len=200):
        out = []
        start = None
        for i, g in enumerate(gap):
            if not g and start is None:
                start = i
            elif g and start is not None:
                if min_len <= i - start <= max_len:
                    out.append((start, i - 1))
                start = None
        if start is not None and min_len <= len(gap) - start <= max_len:
            out.append((start, len(gap) - 1))
        return out

    rows = segs(row_gap)
    cols = segs(col_gap)
    if len(rows) < 2 or len(cols) < 2:
        return None
    boxes = []
    for r0, r1 in rows:
        for c0, c1 in cols:
            boxes.append((cx0 + c0, gy_start + r0, cx0 + c1, gy_start + r1))
    if len(boxes) > 16:
        return None
    return {
        "example": ex_box,
        "boxes": boxes,
        "cols": len(cols),
        "rows": len(rows),
        "card": (cx0, 0, cx1, H - 1),
        "banner": (cx0, by0, cx1, by1),
    }


def _parse_cells(content: str) -> list[int] | None:
    """解析模型返回的格子编号：{"cells":[3,6]}。"""
    text = re.sub(r"^```(?:json)?\s*", "", (content or "").strip())
    text = re.sub(r"\s*```$", "", text)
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
    vals = None
    if isinstance(obj, dict):
        vals = obj.get("cells")
    if not isinstance(vals, list):
        m = re.search(r'"cells"\s*:\s*\[([^\]]*)\]', text)
        if m:
            vals = re.findall(r"\d+", m.group(1))
    if not isinstance(vals, list):
        return None
    out = []
    for v in vals:
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n >= 1 and n not in out:
            out.append(n)
    return out


def _solve_grid(img, cfg: dict, outdir: Path, attempt: int,
                off_x: int, off_y: int, lay: dict) -> list[tuple[float, float]] | None:
    """网格类题型通用解法：每格切割放大并编号，让模型只返回格子编号。

    - 有示例图（题型 G「识别示例图片中所有可见的内容」）：左侧放示例图，右侧编号格。
    - 无示例图（找不同 / 点击所有包含X / 极值单选等）：顶部放题目横幅，下方编号格。
    实测整图直接让模型给坐标会把小狗误认成猫且坐标漂移；切割放大编号后 5/5 稳定。
    返回选中格子中心的页面绝对坐标列表；失败返回 None。
    """
    import concurrent.futures

    from PIL import Image, ImageDraw

    boxes = lay["boxes"]
    cols = lay["cols"]
    has_example = bool(lay.get("example"))
    cell = 150
    pad = 12
    nrows = (len(boxes) + cols - 1) // cols
    sheet_w = 260 + cols * (cell + pad) + pad

    if has_example:
        sheet_h = max(260, nrows * (cell + pad) + pad)
        sheet = Image.new("RGB", (sheet_w, sheet_h), "white")
        ex = img.crop(lay["example"]).resize((230, 230), Image.LANCZOS)
        sheet.paste(ex, (10, 10))
        d = ImageDraw.Draw(sheet)
        d.text((10, 245), "EXAMPLE", fill="black")
        grid_x, grid_y0 = 260, pad
        prompt = (
            "这是一张对比图。左边大图 EXAMPLE 是示例图片，右边是编号 1~%d 的候选图片格"
            "（每格左上角有红色数字编号）。请先看清 EXAMPLE 里有哪些物体，再逐格判断："
            "哪些编号的候选格中出现了 EXAMPLE 里的任意一种物体？"
            "只返回 JSON：{\"cells\":[编号,...]}。没有匹配就返回空数组。只返回 JSON，不要解释。"
            % len(boxes)
        )
    else:
        banner = img.crop(lay["banner"])
        bw = sheet_w - 20
        bh = min(140, max(60, int(banner.height * bw / max(1, banner.width))))
        banner = banner.resize((bw, bh), Image.LANCZOS)
        sheet_h = bh + 20 + nrows * (cell + pad) + pad
        sheet = Image.new("RGB", (sheet_w, sheet_h), "white")
        sheet.paste(banner, (10, 10))
        d = ImageDraw.Draw(sheet)
        grid_x, grid_y0 = 10, bh + 25
        prompt = (
            "图片顶部是 hCaptcha 的中文题目要求，下方是编号 1~%d 的候选图片格"
            "（每格左上角有红色数字编号）。请严格按题目要求逐格判断，"
            "返回符合要求的格子编号 JSON：{\"cells\":[编号,...]}。"
            "如果题目只要求选一个（如找不同、最小/最大），cells 只放一个编号；"
            "如果要求点击所有符合条件的图片，放全部符合条件的编号。"
            "不要把不符合的格子选上，也不要全选。只返回 JSON，不要解释。"
            % len(boxes)
        )

    for idx, b in enumerate(boxes):
        cimg = img.crop(b).resize((cell, cell), Image.LANCZOS)
        r, c = idx // cols, idx % cols
        x = grid_x + c * (cell + pad)
        y = grid_y0 + r * (cell + pad)
        sheet.paste(cimg, (x, y))
        d.rectangle((x, y, x + 36, y + 30), fill="white", outline="red")
        d.text((x + 12, y + 8), str(idx + 1), fill="red")
    tag = "example_match" if has_example else "grid_match"
    sheet_path = outdir / f"{tag}_{int(time.time())}_{attempt}.png"
    sheet.save(str(sheet_path))

    b64 = base64.b64encode(sheet_path.read_bytes()).decode()
    api_key = cfg.get("api_key", "")
    base_url = (cfg.get("base_url") or "https://developer.amd.com.cn/radeon/api/v1").rstrip("/")
    if not api_key:
        return None
    model = cfg.get("model") or "DeepSeek-V4.1-Flash"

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
                    "temperature": 0, "max_tokens": 120,
                },
                timeout=int(cfg.get("timeout", 90)),
            )
            cells = _parse_cells(r.json()["choices"][0]["message"]["content"])
            if not cells:
                return []
            cells = [c for c in cells if 1 <= c <= len(boxes)]
            # 过滤掉明显异常的全选/越界结果
            if len(cells) > max(4, len(boxes) // 2):
                return None
            return cells
        except Exception as exc:  # noqa: BLE001
            log.warning("网格题型投票失败：%s", exc)
            return None

    votes_n = int(cfg.get("votes", 5))
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(votes_n, 5)) as ex_:
        results = [c for c in ex_.map(one, range(votes_n)) if c is not None]
    if not results:
        return None
    from collections import Counter

    counter = Counter(c for cells in results for c in cells)
    threshold = max(2, votes_n // 2 + 1)
    picked = sorted(c for c, n in counter.items() if n >= threshold)
    log.info("hCaptcha 网格题型（%s）：%d 个有效投票=%s，票数=%s，选中格子=%s",
             "示例图多选" if has_example else "题目指令", len(results), results,
             dict(counter), picked)
    if not picked:
        return None
    pts = []
    for n in picked:
        b = boxes[n - 1]
        cx = (b[0] + b[2]) / 2 + off_x
        cy = (b[1] + b[3]) / 2 + off_y
        pts.append((cx, cy))
    return pts


def _click_submit(page) -> bool:
    """点击 hCaptcha 的「下一个/验证」按钮（按钮在 challenge iframe 内部）。"""
    frame = find_hcaptcha_frame(page)
    scopes = [frame, page] if frame is not None else [page]
    keys = ["text=下一个", "text=下一步", "text=验证", "text=检查", "text=确认", "text=提交"]
    for scope in scopes:
        loc = _first(scope, keys, timeout=1200)
        if loc is not None:
            try:
                loc.click()
                log.info("hCaptcha 已点击提交/下一页按钮")
                return True
            except Exception:  # noqa: BLE001
                continue
    log.warning("hCaptcha 未找到提交/下一页按钮")
    return False


def _refresh_captcha(page) -> bool:
    """点击 hCaptcha 的「换一张/刷新」按钮换一道新题（按钮在 challenge iframe 内部）。

    用于图块未加载导致连续识别返回空时主动换题，而不是对着同一张空图反复重试。
    找不到按钮时返回 False，由调用方改走「延长等待」或「回退通用识别」。
    """
    frame = find_hcaptcha_frame(page)
    scopes = [frame, page] if frame is not None else [page]
    keys = REFRESH_SELECTORS + ["text=换一题", "text=换一个", "[aria-label*='Refresh']"]
    for scope in scopes:
        loc = _first(scope, keys, timeout=1000)
        if loc is not None:
            try:
                loc.click()
                log.info("hCaptcha 已点击「换一张」换题")
                return True
            except Exception:  # noqa: BLE001
                continue
    return False


def _wait_hcaptcha_gone(page, timeout_ms: int = 8000) -> bool:
    """等待 hCaptcha 窗口消失（通过后 iframe 会隐藏或移除）。连续 3 次不可见才算消失。"""
    waited = 0
    hidden_streak = 0
    while waited < timeout_ms:
        page.wait_for_timeout(700)
        waited += 700
        if has_hcaptcha(page):
            hidden_streak = 0
        else:
            hidden_streak += 1
            if hidden_streak >= 3:
                return True
    return False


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
    grid_empty_streak = 0  # 网格题连续返回空结果的次数（图块未加载/题型不符的信号）

    for attempt in range(1, max_attempts + 1):
        if not has_hcaptcha(page):
            log.info("hCaptcha 已消失/隐藏，视为通过")
            return True

        # 等题目 iframe 真正渲染出来（有时 frame 存在但画面还没出现）
        hbox = None
        for _ in range(10):
            hbox = _hcaptcha_visible_box(page)
            if hbox:
                break
            page.wait_for_timeout(800)
        if not hbox:
            if not has_hcaptcha(page):
                log.info("hCaptcha iframe 已隐藏，视为通过")
                return True
            log.warning("未找到可见的 hCaptcha 题目窗口（%d/%d），等待后重试", attempt, max_attempts)
            page.wait_for_timeout(1500)
            continue

        # 等淡入动画和图块加载完成，避免截到半透明/空白图块（实测会导致误判）
        page.wait_for_timeout(1800)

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

        # 网格类题型（示例图多选 / 找不同 / 点击所有包含X / 极值单选等）统一走
        # 「切割放大 + 编号」方案：实测整图坐标识别会把狗误认成猫且坐标漂移。
        lay = None
        try:
            lay = _detect_grid_layout(crop)
        except Exception as exc:  # noqa: BLE001
            log.warning("hCaptcha 布局检测异常：%s", exc)
        if lay and len(lay.get("boxes", [])) >= 4:
            square_ok = all(
                0.7 <= (b[2] - b[0]) / max(1, b[3] - b[1]) <= 1.4
                for b in lay["boxes"]
            )
            if square_ok:
                pts = _solve_grid(crop, cfg, outdir, attempt, off_x, off_y, lay)
                if pts:
                    log.info("hCaptcha 网格题型点击 %s", pts)
                    for px, py in pts:
                        page.mouse.click(px, py)
                        page.wait_for_timeout(random.randint(180, 380))
                    _click_submit(page)
                    if _wait_hcaptcha_gone(page):
                        log.info("hCaptcha 通过（第 %d 次尝试，网格题型）", attempt)
                        return True
                    log.info("hCaptcha 网格题型已提交，继续识别下一页/重试当前页（第 %d/%d 轮）",
                             attempt, max_attempts)
                    page.wait_for_timeout(1000)
                    continue
                # 网格题 5 票全空，通常是图块还没异步加载出来（对比图候选格是空白的），
                # 不是模型识别错。单纯等 1.5 秒重试同一张图往往连续空到耗尽尝试。
                # 加强：①延长等待让图块加载 ②连续 2 次空就点「换一张」换题
                # ③连续 3 次空则跳出网格分支，回退通用 prompt 按题干文字识别。
                grid_empty_streak += 1
                log.warning("hCaptcha 网格题型未识别出目标格（%d/%d，连续空 %d 次）",
                            attempt, max_attempts, grid_empty_streak)
                if grid_empty_streak >= 2:
                    changed = _refresh_captcha(page)
                    if changed:
                        log.info("hCaptcha 连续空结果，已点「换一张」换题")
                        grid_empty_streak = 0
                        page.wait_for_timeout(2500)
                        continue
                if grid_empty_streak >= 3:
                    # 一直空说明这张图/这类网格布局识别不了，回退通用 prompt 重新判断题型
                    log.warning("hCaptcha 网格题连续 %d 次空，回退通用视觉识别", grid_empty_streak)
                    grid_empty_streak = 0
                    page.wait_for_timeout(3000)  # 让图块有更长时间加载
                    # 不 continue，落到下面的通用 prompt 分支
                else:
                    page.wait_for_timeout(2500)  # 比原来的 1500 更久，给图块加载时间
                    continue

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
            "G 示例图多选「识别示例图片中所有可见的内容」：右上角小图是示例图，下方网格是候选图。"
            "先看清示例图里有哪些物体，再逐格判断：候选格只要出现其中任意一种物体就选中；"
            "示例图里没有的物体一律不选。匹配的格子通常只有 1~3 个，"
            "绝对不允许把网格全选；返回所有匹配格子的中心 "
            "{\"type\":\"clicks\",\"points\":[[x,y],...]}\n"
            "H 条件多选/数量点选「选出两座最矮的塔」「找出最高的两个」「点击X个…」："
            "图中是多个同类物体，按题目要求逐个比较（高度/大小/颜色等），"
            "题目说几个就返回几个点，每个点落在对应物体中心，"
            "返回 {\"type\":\"clicks\",\"points\":[[x,y],...]}\n"
            f"所有坐标是相对这张 {iw}x{ih} 截图的像素值。只返回 JSON，不要解释。"
        )
        action = _vision_action(img, prompt, cfg)
        if action is None:
            log.warning("hCaptcha 未识别到操作（%d/%d），重试当前页", attempt, max_attempts)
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
            if len(action["points"]) >= 8:
                # hCaptcha 不会要求把 9 个格子全选；这是模型把「所有可见内容」误读成「全选」。
                log.warning("hCaptcha 多点结果疑似全选（%d 个点），拒绝执行，重试当前页", len(action["points"]))
                action = None
            else:
                abs_pts = [(px + off_x, py + off_y) for px, py in action["points"]]
                log.info("hCaptcha 多点 %s", abs_pts)
                for px, py in abs_pts:
                    page.mouse.click(px, py)
                    page.wait_for_timeout(random.randint(150, 350))
                # 只点一次「下一个/验证」：第一页点「下一个」会进入第二页，
                # 第二页由外层循环继续识别，不能再盲点一次提交。
                _click_submit(page)
        else:  # click
            cx, cy = action["x"] + off_x, action["y"] + off_y
            log.info("hCaptcha 点击 (%.0f,%.0f)", cx, cy)
            page.mouse.click(cx, cy)

        if _wait_hcaptcha_gone(page):
            log.info("hCaptcha 通过（第 %d 次尝试，%s）", attempt, action["type"] if action else "无操作")
            return True

        # 仍存在：如果第一页答对，这里就是第二页；如果答错，就重试当前页。
        # 不刷新，下一轮直接识别当前显示的题目，保证两页验证能连续做完。
        log.info("hCaptcha 仍存在，继续识别下一页/重试当前页（第 %d/%d 轮）", attempt, max_attempts)
        page.wait_for_timeout(1000)

    raise CaptchaError(f"hCaptcha 尝试 {max_attempts} 次仍未通过，截图见 {outdir}")


def solve(page, cfg: dict, screenshot_dir: str = "output") -> bool:
    if has_hcaptcha(page):
        return solve_hcaptcha(page, cfg, screenshot_dir)
    return True
