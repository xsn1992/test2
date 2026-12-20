"""用 Pillow 画竖屏幻灯片，再用 ffmpeg 合成 mp4。

方案A：在原有 Pillow 架构上升级观感（零新增依赖）：
  - 逐句高亮字幕（基于 edge-tts 词级时间轴，读到哪亮哪）
  - 每张画面缓慢推近（zoompan）
  - 画面切换淡入淡出
  - 顶部日期标签 + 进度条、标题强调线、底部页脚
  - 失败时主流程自动回退旧版静态分段渲染，保证不断更
"""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger(__name__)

W, H = 1080, 1920
BG = (11, 15, 26)
CARD = (22, 28, 42)
FG = (232, 236, 245)
MUTED = (140, 150, 172)
ACCENT = (255, 92, 92)
READ = (247, 249, 255)
DIM = (196, 205, 224)
CHIP_FILL = (54, 24, 28)
CHIP_BORDER = (150, 62, 62)
CHIP_TEXT = (255, 214, 214)
TRACK = (38, 46, 66)
PAGE_FG = (223, 230, 245)
DISCLAIMER_BODY = (176, 186, 206)
DEFAULT_DISCLAIMER = (
    "仅为系统个人操作建议，不构成任何投资建议。"
    "以上内容仅为公开市场信息梳理与知识分享，市场有风险，投资需谨慎。"
)

FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "/System/Library/Fonts/PingFang.ttc",
]


def _font_path() -> str:
    for p in FONT_CANDIDATES:
        if Path(p).exists():
            return p
    raise RuntimeError("未找到中文字体，请先安装 fonts-noto-cjk")


def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(_font_path(), size)


_OPEN_PUNCT = "（《“‘『【〈「"
_CLOSE_PUNCT = "，。；：、！？）》”』】〉」…—%"


def _is_token_char(ch: str) -> bool:
    """数字/英文/百分号等连续片段，折行时尽量不拆开。"""
    return ch.isascii() and (ch.isalnum() or ch in ".%+-/")


def _wrap_offsets(
    draw: ImageDraw.ImageDraw, text: str, font, max_w: int
) -> list[tuple[str, int]]:
    """按宽度折行，同时记录每行在原文中的起始下标（用于高亮定位）。

    带中文排版禁则：收尾标点不落行首（允许轻微溢出）、开启标点不落行尾。
    """
    lines: list[tuple[str, int]] = []
    pos = 0
    for para in text.split("\n"):
        n = len(para)
        if n == 0:
            lines.append(("", pos))
            pos += 1
            continue
        i = 0
        while i < n:
            j = i
            cur = ""
            while j < n and draw.textlength(cur + para[j], font=font) <= max_w:
                cur += para[j]
                j += 1
            if j >= n:
                lines.append((para[i:n], pos + i))
                break
            if j == i:  # 单个字符都放不下，强制放一个避免死循环
                j = i + 1
                lines.append((para[i:j], pos + i))
                i = j
                continue
            # 不把数字/英文/百分比从中间断开（如 4.994% / 1.46%）
            if _is_token_char(para[j]) and _is_token_char(para[j - 1]):
                k = j
                while k > i + 1 and _is_token_char(para[k - 1]):
                    k -= 1
                if k > i:
                    j = k
            if para[j] in _CLOSE_PUNCT:
                # 行首禁则：把标点收进当前行（最多溢出 1 字）
                j += 1
                lines.append((para[i:j], pos + i))
                i = j
                continue
            k = j
            while k > i + 1 and para[k - 1] in _OPEN_PUNCT:
                k -= 1  # 行尾禁则：开启标点挪到下一行
            lines.append((para[i:k], pos + i))
            i = k
        pos += n + 1
    return lines


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> list[str]:
    return [ln for ln, _ in _wrap_offsets(draw, text, font, max_w)]


@lru_cache(maxsize=1)
def _bg_base() -> Image.Image:
    """深色渐变底图（右上微光），只生成一次后复制使用。"""
    try:
        import numpy as np

        y = np.linspace(0.0, 1.0, H, dtype=np.float32)[:, None]
        x = np.linspace(0.0, 1.0, W, dtype=np.float32)[None, :]
        base = np.array([8, 11, 19], dtype=np.float32)
        glow = np.array([27, 39, 69], dtype=np.float32)
        d = np.sqrt(((x - 0.82) / 0.95) ** 2 + (y / 0.62) ** 2)
        w = np.clip(1.0 - d, 0.0, 1.0)[..., None]
        arr = np.clip(base + (glow - base) * w, 0, 255).astype("uint8")
        return Image.fromarray(arr, "RGB")
    except Exception:  # noqa: BLE001
        return Image.new("RGB", (W, H), BG)


def _base() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = _bg_base().copy()
    return img, ImageDraw.Draw(img)


def _chip(d: ImageDraw.ImageDraw, x: int, y: int, text: str, size: int = 30) -> None:
    f = _font(size)
    tw = d.textlength(text, font=f)
    w = int(tw + 40)
    h = size + 22
    d.rounded_rectangle(
        [x, y, x + w, y + h], radius=h // 2, fill=CHIP_FILL, outline=CHIP_BORDER, width=2
    )
    d.text((x + 20, y + 9), text, font=f, fill=CHIP_TEXT)


def _progress_bar(d: ImageDraw.ImageDraw, progress: float) -> None:
    x0, x1, y = 80, W - 80, 178
    d.rounded_rectangle([x0, y, x1, y + 6], radius=3, fill=TRACK)
    p = max(0.0, min(1.0, progress))
    if p > 0.001:
        xr = x0 + max(8, int((x1 - x0) * p))
        d.rounded_rectangle([x0, y, min(xr, x1), y + 6], radius=3, fill=ACCENT)


def _header(
    d: ImageDraw.ImageDraw, date_str: str, label: str, progress: float
) -> None:
    chip_text = f"{date_str} · {label}" if date_str else (label or "市场复盘")
    _chip(d, 80, 92, chip_text, 30)
    f = _font(28)
    tag = "市场复盘"
    d.text((W - 80 - d.textlength(tag, font=f), 100), tag, font=f, fill=MUTED)
    _progress_bar(d, progress)


def _footer(d: ImageDraw.ImageDraw, idx: int, total: int) -> None:
    f = _font(26)
    d.text((80, H - 108), "市场复盘 · 仅供参考", font=f, fill=MUTED)
    pg = f"{idx:02d} / {total:02d}"
    d.text((W - 80 - d.textlength(pg, font=f), H - 108), pg, font=f, fill=PAGE_FG)


def _fit_title(
    d: ImageDraw.ImageDraw,
    title: str,
    max_w: int,
    max_lines: int = 2,
    start: int = 68,
    min_size: int = 40,
) -> tuple[list[str], int]:
    """标题自适应字号与折行，尽量一行放下、最多 max_lines 行。"""
    size = start
    while size >= min_size:
        f = _font(size)
        lines = _wrap(d, title, f, max_w)
        if len(lines) <= max_lines:
            return lines, size
        size -= 4
    f = _font(min_size)
    return _wrap(d, title, f, max_w)[:max_lines], min_size


def _slide_cover(
    payload: dict, date_str: str, label: str, idx: int, total: int, progress: float = 0.0
) -> Image.Image:
    img, d = _base()
    _header(d, date_str, label, progress)

    title = payload.get("cover_title", "市场复盘")
    tlines, tsize = _fit_title(d, title, W - 160, max_lines=3, start=94, min_size=56)
    tf = _font(tsize)
    y = 320
    tgap = int(tsize * 1.28)
    for line in tlines:
        d.text((80, y), line, font=tf, fill=FG)
        y += tgap
    d.rounded_rectangle([80, y + 8, 152, y + 14], radius=3, fill=ACCENT)

    # 亮点卡片：在剩余空间内垂直居中，避免下方大片留白
    hl_f = _font(42)
    hl_items: list[tuple[list[str], int]] = []
    for hl in payload.get("highlights", [])[:3]:
        ls = _wrap(d, hl, hl_f, W - 250)
        hl_items.append((ls, max(118, len(ls) * 56 + 44)))
    area_top = max(y + 96, 640)
    area_bottom = H - 210
    total_h = sum(ch for _, ch in hl_items) + 20 * max(0, len(hl_items) - 1)
    cy = area_top + max(0, (area_bottom - area_top - total_h) // 2)
    for ls, ch in hl_items:
        if cy + ch > area_bottom:
            break
        d.rounded_rectangle([80, cy, W - 80, cy + ch], radius=22, fill=CARD)
        d.ellipse([116, cy + 38, 132, cy + 54], fill=ACCENT)
        ty = cy + 22
        for ln in ls:
            d.text((160, ty), ln, font=hl_f, fill=FG)
            ty += 56
        cy += ch + 20

    _footer(d, idx, total)
    return img


def _draw_body(
    d: ImageDraw.ImageDraw,
    lines: list[tuple[str, int]],
    font,
    size: int,
    y0: int,
    line_gap: int,
    highlight: tuple[int, int] | None,
) -> None:
    """逐字符绘制正文，支持高亮区间（逐句字幕）。"""
    for line_text, start_idx in lines:
        x = 80
        if highlight:
            hs, he = highlight
            seg_s = max(hs, start_idx)
            seg_e = min(he, start_idx + len(line_text))
            if seg_e > seg_s:
                xs = x + d.textlength(line_text[: seg_s - start_idx], font=font)
                xe = x + d.textlength(line_text[: seg_e - start_idx], font=font)
                d.rounded_rectangle(
                    [xs - 5, y0 - 6, xe + 5, y0 + size + 10],
                    radius=10,
                    fill=(124, 34, 42),
                )
        for i, ch in enumerate(line_text):
            g = start_idx + i
            if highlight is None:
                color = (226, 232, 245)
            elif g < highlight[0]:
                color = READ
            elif g < highlight[1]:
                color = (255, 255, 255)
            else:
                color = DIM
            d.text((x, y0), ch, font=font, fill=color)
            x += d.textlength(ch, font=font)
        y0 += line_gap


def _slide_text(
    sec: dict,
    idx: int,
    total: int,
    date_str: str = "",
    label: str = "市场复盘",
    highlight: tuple[int, int] | None = None,
    progress: float = 0.0,
) -> Image.Image:
    img, d = _base()
    _header(d, date_str, label, progress)

    title = sec.get("title", "")
    content = sec.get("content", "")

    # 标题：自适应字号，最多两行；下方一条强调线
    tlines, tsize = _fit_title(d, title, W - 160, max_lines=2, start=64, min_size=40)
    tf = _font(tsize)
    y = 236
    tgap = int(tsize * 1.26)
    for line in tlines:
        d.text((80, y), line, font=tf, fill=FG)
        y += tgap
    y += 10
    d.rounded_rectangle([80, y, 152, y + 6], radius=3, fill=ACCENT)
    y += 46

    # 正文：按可用高度自适应字号（尽量大、保证全部文字在画面内）
    max_y = H - 190
    body_size = 64
    font = _font(body_size)
    line_gap = int(body_size * 1.62)
    lines = _wrap_offsets(d, content, font, W - 160)
    while body_size > 30 and y + len(lines) * line_gap > max_y:
        body_size -= 2
        font = _font(body_size)
        line_gap = int(body_size * 1.62)
        lines = _wrap_offsets(d, content, font, W - 160)
    # 内容很短时（如只有一两行）稍微下移，避免全部挤在顶部
    spare = max_y - y - len(lines) * line_gap
    if spare > 120:
        y += min(spare // 2, 80)
    _draw_body(d, lines, font, body_size, y, line_gap, highlight)

    _footer(d, idx, total)
    return img


def _slide_disclaimer(
    payload: dict,
    idx: int,
    total: int,
    date_str: str = "",
    label: str = "市场复盘",
    progress: float = 0.0,
) -> Image.Image:
    img, d = _base()
    _header(d, date_str, label, progress)
    d.text((80, 250), "风险提示", font=_font(68), fill=FG)
    d.rounded_rectangle([80, 350, 152, 356], radius=3, fill=ACCENT)
    text = payload.get("disclaimer", DEFAULT_DISCLAIMER)
    y = 430
    f = _font(44)
    for line in _wrap(d, text, f, W - 160):
        d.text((80, y), line, font=f, fill=DISCLAIMER_BODY)
        y += 74
    _footer(d, idx, total)
    return img


def render_slides(
    payload: dict, out_dir: Path, date_str: str = "", label: str = "市场复盘"
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)

    builders = [lambda i, n: _slide_cover(payload, date_str, label, i, n)]
    for sec in payload.get("sections", []):
        builders.append(lambda i, n, s=sec: _slide_text(s, i, n, date_str, label))
    builders.append(lambda i, n: _slide_disclaimer(payload, i, n, date_str, label))

    total = len(builders)
    paths: list[Path] = []
    for i, fn in enumerate(builders, start=1):
        p = out_dir / f"slide_{i:02d}.png"
        fn(i, total).save(p)
        paths.append(p)
    return paths


# ===================== 方案A：逐句高亮状态规划 =====================

_PUNCT = "，。；：、！？,;:!?…—"


def _split_phrases(text: str) -> list[tuple[int, int]]:
    """把正文切成适合高亮的短语（按标点断句，过长再切）。"""
    spans: list[tuple[int, int]] = []
    n = len(text)
    start = 0
    i = 0
    while i < n:
        ch = text[i]
        if ch in _PUNCT:
            j = i + 1
            while j < n and text[j] in _PUNCT:
                j += 1
            spans.append((start, j))
            start = j
            i = j
        elif i - start >= 18:
            spans.append((start, i + 1))
            start = i + 1
            i += 1
        else:
            i += 1
    if start < n:
        spans.append((start, n))
    # 合并「纯标点」碎片到前一个短语（避免出现只高亮一个「。」的状态）
    cleaned: list[tuple[int, int]] = []
    for s, e in spans:
        seg = text[s:e]
        has_content = any(c.strip() and c not in _PUNCT for c in seg)
        if not has_content:
            if cleaned:
                cleaned[-1] = (cleaned[-1][0], e)
            continue
        cleaned.append((s, e))
    return cleaned


def _char_times(norm_count: int, boundaries: list[dict]) -> list[float] | None:
    """把词级时间轴映射为「显示文本第 k 个有效字符」的发音时刻。

    按序号比例映射，对 TTS 把数字读法展开等差异也稳健；无时间轴返回 None。
    """
    if not boundaries or norm_count <= 0:
        return None
    bchars = []
    for b in boundaries:
        k = sum(1 for c in (b.get("text") or "") if c.strip() and c not in _PUNCT)
        if k > 0:
            bchars.append((float(b.get("start", 0.0)), float(b.get("end", 0.0)), k))
    if not bchars:
        return None
    total_spoken = sum(k for _, _, k in bchars)
    if total_spoken <= 0:
        return None
    times: list[float] = []
    for i in range(norm_count):
        pos = (i + 0.5) / norm_count * total_spoken
        acc = 0.0
        for st, en, k in bchars:
            if pos < acc + k:
                local = (pos - acc) / k
                times.append(st + (en - st) * local)
                break
            acc += k
        else:
            times.append(bchars[-1][1])
    return times


def _plan_states(
    text: str, boundaries: list[dict], dur: float
) -> list[tuple[float, float, tuple[int, int] | None]]:
    """规划一张幻灯片的高亮状态时间轴：[(start, end, highlight_range|None), ...]"""
    dur = max(float(dur), 0.2)
    if not text or not text.strip():
        return [(0.0, dur, None)]
    phrases = _split_phrases(text)
    if not phrases:
        return [(0.0, dur, None)]

    norm_idx = [i for i, c in enumerate(text) if c.strip() and c not in _PUNCT]
    times = _char_times(len(norm_idx), boundaries)

    spans: list[tuple[int, int, float, float]] = []
    if times is not None:
        for s, e in phrases:
            ks = [k for k, oi in enumerate(norm_idx) if s <= oi < e]
            if ks:
                t0 = times[ks[0]]
                spans.append((s, e, t0, t0))
            else:
                spans.append((s, e, 0.0, 0.0))
        # 用下一短语起点作为当前终点；最后一段到 dur
        fixed: list[tuple[int, int, float, float]] = []
        for i, (s, e, t0, _) in enumerate(spans):
            t0 = max(0.0, min(dur, t0))
            t1 = spans[i + 1][2] if i + 1 < len(spans) else dur
            t1 = max(t0 + 0.02, min(dur, t1))
            fixed.append((s, e, t0, t1))
        # 保证首尾覆盖与单调
        out: list[tuple[int, int, float, float]] = []
        cur = 0.0
        for s, e, t0, t1 in fixed:
            t0 = max(t0, cur)
            t1 = max(t1, t0 + 0.02)
            out.append((s, e, t0, t1))
            cur = t1
        if out:
            if out[0][2] > 0.25:
                out.insert(0, (-1, -1, 0.0, out[0][2]))  # type: ignore[arg-type]
            else:
                out[0] = (out[0][0], out[0][1], 0.0, out[0][3])
            last = out[-1]
            out[-1] = (last[0], last[1], last[2], dur)
        spans = out
    else:
        # 无词级时间轴：按字数比例回退（仍比整段静态好）
        total_chars = sum(max(1, len(text[s:e].strip())) for s, e in phrases)
        t = 0.0
        for s, e in phrases:
            d = dur * max(1, len(text[s:e].strip())) / total_chars
            spans.append((s, e, t, t + d))
            t += d
        if spans:
            last = spans[-1]
            spans[-1] = (last[0], last[1], last[2], dur)

    states: list[tuple[float, float, tuple[int, int] | None]] = []
    for s, e, t0, t1 in spans:
        hl = None if s < 0 else (s, e)
        states.append((t0, t1, hl))
    return states or [(0.0, dur, None)]


def _paginate_text(text: str, cap: int = 260) -> list[tuple[int, int]]:
    """把长正文切页：优先在句子边界断开，单句超长时退回按短语断，每页不超过 cap 字。"""
    n = len(text)
    if n <= cap:
        return [(0, n)]
    # 1) 按句末标点切句
    sents: list[tuple[int, int]] = []
    start = 0
    for i, ch in enumerate(text):
        if ch in "。！？!?":
            sents.append((start, i + 1))
            start = i + 1
    if start < n:
        sents.append((start, n))
    # 2) 句子作为分页单位；单句超过 cap 时用短语切分它
    phrases = _split_phrases(text)
    units: list[tuple[int, int]] = []
    pi = 0
    for s, e in sents:
        if e - s <= cap:
            units.append((s, e))
            continue
        while pi < len(phrases) and phrases[pi][1] <= s:
            pi += 1
        while pi < len(phrases) and phrases[pi][0] < e:
            ps, pe = phrases[pi]
            units.append((max(ps, s), min(pe, e)))
            pi += 1
    if not units:
        units = phrases or [(0, n)]
    # 3) 贪心合并成页
    pages: list[tuple[int, int]] = []
    ps, pe = units[0]
    for s, e in units[1:]:
        if e - ps > cap and text[ps:pe].strip():
            pages.append((ps, pe))
            ps, pe = s, e
        else:
            pe = e
    if text[ps:pe].strip():
        pages.append((ps, pe))
    # 尾页太短就并回上一页（避免只闪一两秒的孤页）
    if len(pages) > 1 and pages[-1][1] - pages[-1][0] < cap // 4:
        pages[-2] = (pages[-2][0], pages[-1][1])
        pages.pop()
    return pages or [(0, n)]


def _section_page_states(
    text: str, boundaries: list[dict], D: float, cap: int = 260
) -> list[tuple[tuple[int, int], float, list[tuple[float, float, tuple[int, int] | None]]]]:
    """把一段正文按页切分，并把全局高亮时间轴映射为每页的局部时间轴。

    返回 [(页区间, 页时长, 页内状态列表), ...]，各页时长之和 == D，
    因此分页后仍然与整段音频严格对齐（音频是一条连续音轨，按累计时间对齐）。
    """
    pages = _paginate_text(text, cap)
    if len(pages) == 1:
        return [((0, len(text)), D, _plan_states(text, boundaries, D))]

    states = _plan_states(text, boundaries, D)
    groups: list[list[tuple[float, float, tuple[int, int] | None]]] = [[] for _ in pages]
    for t0, t1, hl in states:
        if hl is None:
            pi = 0 if t0 <= 0.001 else len(pages) - 1
        else:
            pi = len(pages) - 1
            for k, (a, b) in enumerate(pages):
                if hl[0] < b:
                    pi = k
                    break
        groups[pi].append((t0, t1, hl))

    starts: list[float] = []
    for k, g in enumerate(groups):
        if k == 0:
            starts.append(0.0)
        else:
            st = g[0][0] if g else starts[-1]
            starts.append(max(starts[-1], min(D, st)))

    out: list[tuple[tuple[int, int], float, list[tuple[float, float, tuple[int, int] | None]]]] = []
    for k, ((a, b), g) in enumerate(zip(pages, groups)):
        p0 = starts[k]
        p1 = starts[k + 1] if k + 1 < len(pages) else D
        p1 = max(p0 + 0.05, p1)
        dur = p1 - p0
        local: list[tuple[float, float, tuple[int, int] | None]] = []
        for t0, t1, hl in g:
            l0 = max(0.0, min(dur, t0 - p0))
            l1 = max(l0 + 0.02, min(dur, t1 - p0))
            if hl is None:
                local.append((l0, l1, None))
            else:
                hs = max(a, hl[0]) - a
                he = min(b, hl[1]) - a
                local.append((l0, l1, (hs, he) if he > hs else None))
        if not local:
            local = [(0.0, dur, None)]
        if local[0][0] > 0.001:
            local.insert(0, (0.0, local[0][0], None))
        last = local[-1]
        if last[1] < dur:
            local[-1] = (last[0], dur, last[2])
        out.append(((a, b), dur, local))
    return out


def render_animated_slides(
    payload: dict,
    out_dir: Path,
    date_str: str,
    label: str,
    durations: list[float],
    boundaries: list[list[dict]],
) -> list[tuple[list[Path], list[float]]]:
    """按逐句高亮时间轴渲染多状态图。

    返回与画面顺序一致的列表：每项 (状态图路径列表, 状态时长列表)。
    顺序：封面 → sections（超长段落自动分页）→ 免责声明。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    sections = payload.get("sections", [])

    # 逐段规划状态，并展开成实际画面页：(kind, obj, 页区间, 页时长, 状态列表)
    plan: list[tuple[str, object, tuple[int, int] | None, float, list]] = []
    D0 = max(float(durations[0]) if durations else 5.0, 0.5)
    plan.append(("cover", None, None, D0, [(0.0, D0, None)]))

    for si, sec in enumerate(sections, start=1):
        D = max(float(durations[si]) if si < len(durations) else 5.0, 0.5)
        bnd = boundaries[si] if si < len(boundaries) else []
        text = (sec or {}).get("content", "")
        if not text.strip():
            plan.append(("text", sec, (0, 0), D, [(0.0, D, None)]))
            continue
        for k, (pr, pdur, states) in enumerate(_section_page_states(text, bnd or [], D)):
            sec_obj = sec
            if k > 0:  # 续页在标题上加「（续）」，避免看起来像重复画面
                sec_obj = dict(sec)
                sec_obj["title"] = (sec.get("title") or "") + "（续）"
            plan.append(("text", sec_obj, pr, pdur, states))

    di = len(sections) + 1
    Dd = max(float(durations[di]) if di < len(durations) else 5.0, 0.5)
    bndd = boundaries[di] if di < len(boundaries) else []
    dtext = payload.get("disclaimer", DEFAULT_DISCLAIMER)
    plan.append(("disclaimer", payload, None, Dd, _plan_states(dtext, bndd or [], Dd)))

    total = len(plan)
    total_dur = sum(p[3] for p in plan) or 1.0
    t_acc = 0.0
    result: list[tuple[list[Path], list[float]]] = []
    for idx, (kind, obj, pr, D, states) in enumerate(plan, start=1):
        imgs: list[Path] = []
        durs: list[float] = []
        for k, (t0, t1, hl) in enumerate(states):
            dur = max(0.02, t1 - t0)
            prog = (t_acc + max(0.0, min(D, t0))) / total_dur
            if kind == "cover":
                img = _slide_cover(payload, date_str, label, idx, total, progress=prog)
            elif kind == "text":
                sec_obj = obj  # type: ignore[assignment]
                full = (sec_obj or {}).get("content", "")  # type: ignore[union-attr]
                if pr is not None and pr != (0, len(full)):
                    a, b = pr
                    sec_obj = dict(sec_obj)  # type: ignore[arg-type]
                    sec_obj["content"] = full[a:b]
                img = _slide_text(
                    sec_obj, idx, total, date_str, label, highlight=hl, progress=prog  # type: ignore[arg-type]
                )
            else:
                img = _slide_disclaimer(payload, idx, total, date_str, label, progress=prog)
            p = out_dir / f"slide_{idx:02d}_s{k:02d}.png"
            img.save(p)
            imgs.append(p)
            durs.append(dur)
        ssum = sum(durs) or 1.0
        durs = [d * D / ssum for d in durs]
        result.append((imgs, durs))
        t_acc += D
    return result


@lru_cache(maxsize=1)
def _ffmpeg_exe() -> str:
    """定位 ffmpeg：优先系统 PATH（云端 apt 安装），本地缺失时回退 imageio-ffmpeg 自带二进制。"""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return "ffmpeg"


@lru_cache(maxsize=1)
def _ffprobe_exe() -> str | None:
    exe = shutil.which("ffprobe")
    if exe:
        return exe
    # imageio-ffmpeg 不附带 ffprobe；尝试同目录查找
    ff = _ffmpeg_exe()
    cand = Path(ff).with_name("ffprobe.exe" if ff.lower().endswith(".exe") else "ffprobe")
    return str(cand) if cand.exists() else None


def _run_ffmpeg(cmd: list[str], what: str) -> None:
    """执行 ffmpeg，失败时把 stderr 尾部写进日志（否则排查只能靠猜）。"""
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if r.returncode != 0:
        tail = (r.stderr or "")[-2000:]
        log.error("ffmpeg 失败（%s，rc=%s）：\n%s", what, r.returncode, tail)
        raise RuntimeError(f"ffmpeg {what} 失败：rc={r.returncode}")


def audio_duration(path: Path) -> float:
    probe = _ffprobe_exe()
    if probe:
        r = subprocess.run(
            [
                probe, "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=nw=1:nk=1", str(path),
            ],
            capture_output=True, text=True,
        )
        try:
            return float((r.stdout or "").strip() or 0)
        except ValueError:
            return 0.0
    # 回退：没有 ffprobe 时用 ffmpeg -i 的 Duration 行解析（本地开发环境用）
    r = subprocess.run(
        [_ffmpeg_exe(), "-hide_banner", "-i", str(path)],
        capture_output=True, text=True, errors="replace",
    )
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
    if not m:
        return 0.0
    h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return h * 3600 + mi * 60 + s


def build_video_with_effects(
    slide_states: list[tuple[list[Path], list[float]]],
    audio: Path | None,
    out_path: Path,
    fps: int = 30,
    min_seconds: float = 0.8,
    zoom: float = 0.04,
    fade: float = 0.22,
) -> Path:
    """方案A：每张幻灯片按状态图时长合成（缓慢推近 + 淡入淡出），再拼接并混入配音。

    slide_states: render_animated_slides 的输出，与音频段严格一一对应。
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path = out_path.resolve()
    work = out_path.parent / "segments"
    work.mkdir(parents=True, exist_ok=True)
    seg_files: list[Path] = []

    for i, (imgs, durs) in enumerate(slide_states, start=1):
        if not imgs:
            continue
        D = sum(durs)
        if D < min_seconds:
            durs = [d * min_seconds / D for d in durs]
            D = min_seconds
        ct = work / f"states_{i:02d}.txt"
        lines: list[str] = []
        for p, d in zip(imgs, durs):
            # 必须用绝对路径：ffmpeg concat 按清单所在目录解析相对路径
            lines.append(f"file '{Path(p).resolve().as_posix()}'")
            lines.append(f"duration {max(0.02, d):.3f}")
        lines.append(f"file '{Path(imgs[-1]).resolve().as_posix()}'")
        ct.write_text("\n".join(lines), encoding="utf-8")

        seg = work / f"seg_{i:02d}.mp4"
        total_frames = max(1, int(round(D * fps)))
        vf = (
            f"fps={fps},"
            f"zoompan=z='min(1+{zoom}*on/{total_frames},1+{zoom})':"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps={fps},"
            f"format=yuv420p,"
            f"fade=t=in:st=0:d={fade},"
            f"fade=t=out:st={max(0.0, D - fade):.3f}:d={fade}"
        )
        _run_ffmpeg(
            [
                _ffmpeg_exe(), "-y", "-f", "concat", "-safe", "0", "-i", str(ct),
                "-vf", vf, "-t", f"{D:.3f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                "-pix_fmt", "yuv420p", str(seg),
            ],
            f"生成分段视频 {i}",
        )
        seg_files.append(seg)

    if not seg_files:
        raise RuntimeError("没有可用的视频分段")

    cat = work / "concat_segments.txt"
    cat.write_text(
        "\n".join(f"file '{Path(p).resolve().as_posix()}'" for p in seg_files), encoding="utf-8"
    )
    silent = out_path.parent / "silent_effects.mp4"
    _run_ffmpeg(
        [
            _ffmpeg_exe(), "-y", "-f", "concat", "-safe", "0", "-i", str(cat),
            "-c", "copy", str(silent),
        ],
        "拼接分段视频(动效版)",
    )

    if audio and audio.exists():
        _run_ffmpeg(
            [
                _ffmpeg_exe(), "-y", "-i", str(silent), "-i", str(audio),
                "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                "-shortest", "-movflags", "+faststart", str(out_path),
            ],
            "混入配音(动效版)",
        )
    else:
        shutil.move(str(silent), str(out_path))
    return out_path


def build_video_with_timings(
    slides: list[Path],
    audio: Path | None,
    durations: list[float],
    out_path: Path,
    fps: int = 30,
    min_seconds: float = 0.8,
) -> Path:
    """按每段音频的精确时长分配画面，做到音画严格对齐。

    slides[i] 对应 durations[i]：音频念第 i 段时，画面正好是第 i 张幻灯片。
    这样从根因上解决「音频先讲、画面后跳」的错位问题。
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    n = len(slides)
    if len(durations) != n:
        raise ValueError(f"画面段数({n})与音频段数({len(durations)})不一致，无法对齐")

    # 每段时长以音频为准，留最小停留时间避免闪帧
    per = [max(float(d), min_seconds) for d in durations]
    if audio and audio.exists():
        total_audio = audio_duration(audio)
        if total_audio > 1:
            # 用音频总时长校准，避免段时长累加误差导致画面与音频尾不同步
            scale = total_audio / sum(per)
            per = [p * scale for p in per]

    concat_txt = out_path.parent / "concat_timed.txt"
    lines: list[str] = []
    for s, d in zip(slides, per):
        lines.append(f"file '{Path(s).resolve().as_posix()}'")
        lines.append(f"duration {d:.3f}")
    lines.append(f"file '{Path(slides[-1]).resolve().as_posix()}'")
    concat_txt.write_text("\n".join(lines), encoding="utf-8")

    silent = out_path.parent / "silent_timed.mp4"
    _run_ffmpeg(
        [
            _ffmpeg_exe(), "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            "-r", str(fps), "-t", f"{sum(per):.3f}", "-pix_fmt", "yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            str(silent),
        ],
        "合成画面(按段对齐)",
    )

    if audio and audio.exists():
        _run_ffmpeg(
            [
                _ffmpeg_exe(), "-y", "-i", str(silent), "-i", str(audio),
                "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                "-shortest", "-movflags", "+faststart", str(out_path),
            ],
            "混入配音(按段对齐)",
        )
    else:
        shutil.move(str(silent), str(out_path))
    return out_path


def build_video(
    slides: list[Path],
    audio: Path | None,
    out_path: Path,
    fps: int = 30,
    base_seconds: float = 5.0,
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    n = len(slides)

    total = base_seconds * n
    if audio and audio.exists():
        dur = audio_duration(audio)
        if dur > 1:
            total = dur
    per = total / n

    concat_txt = out_path.parent / "concat.txt"
    lines: list[str] = []
    for s in slides:
        lines.append(f"file '{Path(s).resolve().as_posix()}'")
        lines.append(f"duration {per:.3f}")
    lines.append(f"file '{Path(slides[-1]).resolve().as_posix()}'")
    concat_txt.write_text("\n".join(lines), encoding="utf-8")

    silent = out_path.parent / "silent.mp4"
    # 注意：不要用 -vsync（新版 ffmpeg 已移除，会报 Unrecognized option 并返回 234），
    # 用 -r 直接输出恒定帧率，兼容 ffmpeg 4/5/6/7/8/9。
    _run_ffmpeg(
        [
            _ffmpeg_exe(), "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            "-r", str(fps), "-t", f"{total:.3f}", "-pix_fmt", "yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            str(silent),
        ],
        "合成画面",
    )

    if audio and audio.exists():
        _run_ffmpeg(
            [
                _ffmpeg_exe(), "-y", "-i", str(silent), "-i", str(audio),
                "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                "-shortest", "-movflags", "+faststart", str(out_path),
            ],
            "混入配音",
        )
    else:
        shutil.move(str(silent), str(out_path))

    return out_path
