"""语音合成。用 edge-tts，免费、无需 API key、GitHub Actions 可直接跑。"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import edge_tts

log = logging.getLogger(__name__)


async def _synth(text: str, voice: str, rate: str, out_path: str) -> None:
    communicate = edge_tts.Communicate(text, voice, rate=rate)
    await communicate.save(out_path)


async def _synth_with_timings(
    text: str, voice: str, rate: str, out_path: str
) -> tuple[bool, list[dict]]:
    """合成语音并收集词级时间轴（edge-tts 的 WordBoundary 事件）。

    返回 (是否成功, boundaries)。boundaries 每项：
      {"start": 秒, "end": 秒, "text": 该词文本}
    时间相对本段音频起点。用于画面逐句高亮字幕。
    """
    # edge-tts 7.x 默认只发 SentenceBoundary，必须显式要 WordBoundary 才有词级时间轴；
    # 老版本（<7）没有 boundary 参数但默认就是词级，做兼容降级。
    try:
        communicate = edge_tts.Communicate(
            text, voice, rate=rate, boundary="WordBoundary"
        )
    except TypeError:
        communicate = edge_tts.Communicate(text, voice, rate=rate)
    audio = bytearray()
    boundaries: list[dict] = []
    async for chunk in communicate.stream():
        ctype = chunk.get("type")
        if ctype == "audio":
            audio.extend(chunk.get("data", b""))
        elif ctype in ("WordBoundary", "SentenceBoundary"):
            off = float(chunk.get("offset", 0) or 0) / 1e7
            dur = float(chunk.get("duration", 0) or 0) / 1e7
            txt = (chunk.get("text") or "").strip()
            if txt:
                boundaries.append(
                    {"start": round(off, 3), "end": round(off + dur, 3), "text": txt}
                )
    if len(audio) <= 1024:
        return False, []
    Path(out_path).write_bytes(bytes(audio))
    return True, boundaries


def synthesize(text: str, voice: str, rate: str, out_path: Path) -> bool:
    """合成语音，成功返回 True。失败时静默降级为无声视频。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # 加超时保护：edge-tts 偶发卡住，不能拖死整个 job
        asyncio.run(asyncio.wait_for(_synth(text, voice, rate, str(out_path)), timeout=120))
        return out_path.exists() and out_path.stat().st_size > 1024
    except Exception as exc:  # noqa: BLE001
        log.warning("TTS 合成失败，将生成无声视频：%s", exc)
        return False


def _synthesize_one(text: str, voice: str, rate: str, out_path: Path) -> tuple[bool, list[dict]]:
    """带超时的单段合成 + 词级时间轴。失败返回 (False, [])。"""
    try:
        return asyncio.run(
            asyncio.wait_for(_synth_with_timings(text, voice, rate, str(out_path)), timeout=120)
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("TTS 合成失败，将生成无声视频：%s", exc)
        return False, []


def _ffmpeg_exe() -> str:
    """定位 ffmpeg：优先系统 PATH（云端 apt 安装），本地缺失时回退 imageio-ffmpeg。"""
    import shutil

    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return "ffmpeg"


def _probe_duration(path: Path) -> float:
    """读音频时长（秒）：优先 ffprobe，缺失时回退 ffmpeg -i 解析。"""
    import re
    import subprocess

    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True,
        )
        v = float((r.stdout or "").strip() or 0)
        if v > 0:
            return v
    except (OSError, ValueError):
        pass
    try:
        r = subprocess.run(
            [_ffmpeg_exe(), "-hide_banner", "-i", str(path)],
            capture_output=True, text=True, errors="replace",
        )
    except OSError:
        return 0.0
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
    if not m:
        return 0.0
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def synthesize_segments_with_timings(
    segments: list[str], voice: str, rate: str, out_path: Path
) -> tuple[Path | None, list[float], list[list[dict]]]:
    """逐段合成语音并返回每段精确时长 + 词级时间轴，用于画面与音频严格对齐 + 逐句高亮。

    返回 (合并后的音频路径, 每段时长列表, 每段词级时间轴列表)。
    任何一段失败都整体回退 None，让调用方降级为无声视频（保持行为一致）。

    段与幻灯片一一对应：segments[i] 对应 slide[i]，画面按 durations[i] 停留，
    从根因上解决「音频先讲、画面后跳」的错位。
    """
    import subprocess

    out_path.parent.mkdir(parents=True, exist_ok=True)
    seg_dir = out_path.parent / "tts_segments"
    seg_dir.mkdir(parents=True, exist_ok=True)
    seg_paths: list[Path] = []
    durations: list[float] = []
    all_boundaries: list[list[dict]] = []

    for i, text in enumerate(segments, 1):
        if not text or not text.strip():
            # 空段（封面页）给一段静音，保持段数对齐，同时留时间看清标题画面
            silence_sec = 1.5
            seg = seg_dir / f"seg_{i:02d}.mp3"
            subprocess.run(
                [_ffmpeg_exe(), "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
                 "-t", str(silence_sec), "-c:a", "libmp3lame", str(seg)],
                capture_output=True, text=True,
            )
            seg_paths.append(seg)
            durations.append(silence_sec)
            all_boundaries.append([])
            continue
        seg = seg_dir / f"seg_{i:02d}.mp3"
        ok, bnd = _synthesize_one(text, voice, rate, seg)
        if not ok:
            log.warning("第 %d 段 TTS 失败，整体降级为无声视频", i)
            return None, [], []
        d = _probe_duration(seg)
        seg_paths.append(seg)
        durations.append(d)
        all_boundaries.append(bnd)

    # 拼接所有段为一个完整音频（concat demuxer，无重编码）
    concat_txt = seg_dir / "concat.txt"
    concat_txt.write_text(
        "\n".join(f"file '{p.as_posix()}'" for p in seg_paths), encoding="utf-8"
    )
    # 统一重编码为 24kHz/mono，避免各段 mp3 编码参数差异导致 concat 后时长错乱
    r = subprocess.run(
        [_ffmpeg_exe(), "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt),
         "-ar", "24000", "-ac", "1", "-c:a", "libmp3lame", "-b:a", "64k", str(out_path)],
        capture_output=True, text=True,
    )
    if r.returncode != 0 or not out_path.exists():
        log.warning("分段音频拼接失败，降级为无声视频：%s", (r.stderr or "")[-300:])
        return None, [], []
    log.info(
        "分段 TTS 完成：%d 段，时长=%s，词级时间轴=%s",
        len(durations),
        [round(x, 1) for x in durations],
        [len(b or []) for b in all_boundaries],
    )
    return out_path, durations, all_boundaries


def synthesize_segments(
    segments: list[str], voice: str, rate: str, out_path: Path
) -> tuple[Path | None, list[float]]:
    """兼容旧调用：返回 (音频路径, 每段时长)。"""
    audio, durations, _ = synthesize_segments_with_timings(segments, voice, rate, out_path)
    return audio, durations
