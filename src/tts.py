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
