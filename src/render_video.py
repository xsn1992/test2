"""用 Pillow 画竖屏幻灯片，再用 ffmpeg 合成 mp4。

不依赖任何付费素材，纯代码出片，GitHub Actions 上可复现。
"""
from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger(__name__)

W, H = 1080, 1920
BG = (11, 15, 26)
CARD = (22, 28, 42)
FG = (232, 236, 245)
MUTED = (140, 150, 172)
ACCENT = (255, 92, 92)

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


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> list[str]:
    lines: list[str] = []
    for para in text.split("\n"):
        cur = ""
        for ch in para:
            if draw.textlength(cur + ch, font=font) <= max_w:
                cur += ch
            else:
                lines.append(cur)
                cur = ch
        lines.append(cur)
    return lines


def _base() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("RGB", (W, H), BG)
    return img, ImageDraw.Draw(img)


def _slide_cover(payload: dict, date_str: str, label: str, idx: int, total: int) -> Image.Image:
    img, d = _base()
    d.text((80, 190), label, font=_font(46), fill=ACCENT)
    d.text((80, 262), date_str, font=_font(36), fill=MUTED)

    y = 400
    for line in _wrap(d, payload.get("cover_title", "市场复盘"), _font(96), W - 160):
        d.text((80, y), line, font=_font(96), fill=FG)
        y += 122

    # 三条要点
    y = max(y + 60, 760)
    for hl in payload.get("highlights", [])[:3]:
        d.rounded_rectangle([80, y, W - 80, y + 128], 22, fill=CARD)
        d.ellipse([118, y + 52, 134, y + 68], fill=ACCENT)
        ty = y + 34
        for line in _wrap(d, hl, _font(44), W - 260):
            d.text((160, ty), line, font=_font(44), fill=FG)
            ty += 56
        y += 152

    d.text((80, H - 130), f"{idx}/{total}", font=_font(30), fill=MUTED)
    return img


def _slide_text(sec: dict, idx: int, total: int) -> Image.Image:
    img, d = _base()
    title = sec.get("title", "")
    content = sec.get("content", "")

    # 标题：字号自适应，长标题自动缩小，保证一行放得下且干净
    title_size = 76
    while title_size > 44 and d.textlength(title, font=_font(title_size)) > W - 160:
        title_size -= 4
    d.text((80, 200), title, font=_font(title_size), fill=FG)
    d.line([80, 320, W - 80, 320], fill=(60, 70, 92), width=3)

    # 正文：按内容长度自适应字号与行距，确保全部文字都在画面内（手机端不裁切）
    body_size = 52 if len(content) <= 90 else (46 if len(content) <= 130 else 40)
    line_gap = int(body_size * 1.55)
    max_y = H - 190  # 给底部页码留白
    font = _font(body_size)
    lines = _wrap(d, content, font, W - 160)
    # 若仍超高，逐级缩小字号直到容纳（极端长段落兜底）
    while lines and 400 + len(lines) * line_gap > max_y and body_size > 28:
        body_size -= 3
        line_gap = int(body_size * 1.55)
        font = _font(body_size)
        lines = _wrap(d, content, font, W - 160)

    y = 400
    for line in lines:
        d.text((80, y), line, font=font, fill=FG)
        y += line_gap

    d.text((80, H - 130), f"{idx}/{total}", font=_font(30), fill=MUTED)
    return img


def _slide_disclaimer(payload: dict, idx: int, total: int) -> Image.Image:
    img, d = _base()
    d.text((80, 300), "风险提示", font=_font(72), fill=FG)
    y = 440
    text = payload.get(
        "disclaimer",
        "仅为系统个人操作建议，不构成任何投资建议。以上内容仅为公开市场信息梳理与知识分享，市场有风险，投资需谨慎。",
    )
    for line in _wrap(d, text, _font(46), W - 160):
        d.text((80, y), line, font=_font(46), fill=MUTED)
        y += 76
    d.text((80, H - 130), f"{idx}/{total}", font=_font(30), fill=MUTED)
    return img


def render_slides(
    payload: dict, out_dir: Path, date_str: str = "", label: str = "市场复盘"
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)

    builders = [lambda i, n: _slide_cover(payload, date_str, label, i, n)]
    for sec in payload.get("sections", []):
        builders.append(lambda i, n, s=sec: _slide_text(s, i, n))
    builders.append(lambda i, n: _slide_disclaimer(payload, i, n))

    total = len(builders)
    paths: list[Path] = []
    for i, fn in enumerate(builders, start=1):
        p = out_dir / f"slide_{i:02d}.png"
        fn(i, total).save(p)
        paths.append(p)
    return paths


def _run_ffmpeg(cmd: list[str], what: str) -> None:
    """执行 ffmpeg，失败时把 stderr 尾部写进日志（否则排查只能靠猜）。"""
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if r.returncode != 0:
        tail = (r.stderr or "")[-2000:]
        log.error("ffmpeg 失败（%s，rc=%s）：\n%s", what, r.returncode, tail)
        raise RuntimeError(f"ffmpeg {what} 失败：rc={r.returncode}")


def audio_duration(path: Path) -> float:
    r = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1", str(path),
        ],
        capture_output=True, text=True,
    )
    return float(r.stdout.strip() or 0)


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
        lines.append(f"file '{s.as_posix()}'")
        lines.append(f"duration {d:.3f}")
    lines.append(f"file '{slides[-1].as_posix()}'")
    concat_txt.write_text("\n".join(lines), encoding="utf-8")

    silent = out_path.parent / "silent_timed.mp4"
    _run_ffmpeg(
        [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            "-r", str(fps), "-pix_fmt", "yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            str(silent),
        ],
        "合成画面(按段对齐)",
    )

    if audio and audio.exists():
        _run_ffmpeg(
            [
                "ffmpeg", "-y", "-i", str(silent), "-i", str(audio),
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
        lines.append(f"file '{s.as_posix()}'")
        lines.append(f"duration {per:.3f}")
    lines.append(f"file '{slides[-1].as_posix()}'")
    concat_txt.write_text("\n".join(lines), encoding="utf-8")

    silent = out_path.parent / "silent.mp4"
    # 注意：不要用 -vsync（新版 ffmpeg 已移除，会报 Unrecognized option 并返回 234），
    # 用 -r 直接输出恒定帧率，兼容 ffmpeg 4/5/6/7/8/9。
    _run_ffmpeg(
        [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            "-r", str(fps), "-pix_fmt", "yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            str(silent),
        ],
        "合成画面",
    )

    if audio and audio.exists():
        _run_ffmpeg(
            [
                "ffmpeg", "-y", "-i", str(silent), "-i", str(audio),
                "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
                "-shortest", "-movflags", "+faststart", str(out_path),
            ],
            "混入配音",
        )
    else:
        shutil.move(str(silent), str(out_path))

    return out_path
