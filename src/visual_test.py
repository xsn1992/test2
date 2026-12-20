"""视觉链路自检：不调用 DeepSeek，用样例文案在云端验证 TTS(词级时间轴)+动效出片。

用法：python -m src.visual_test
产物：output/_visual_test/final.mp4（由 workflow 的「上传产物」步骤带走）
"""
from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.render_video import (  # noqa: E402
    DEFAULT_DISCLAIMER,
    audio_duration,
    build_video_with_effects,
    render_animated_slides,
)
from src.tts import synthesize_segments_with_timings  # noqa: E402

log = logging.getLogger("visual_test")

# 样例文案：不涉及真实行情，仅用于验证排版/高亮/分页/合成链路。
# 第二段故意写长（>260 字），用来验证「长段落自动分页」在云端也生效。
SAMPLE = {
    "headline": "样例稿件：三个观察维度",
    "cover_title": "样例稿件：三个观察维度",
    "highlights": ["外部环境的两条线索", "分层节奏的参考框架", "后续需要盯住的变量"],
    "sections": [
        {
            "title": "外部环境的两条线索",
            "content": (
                "先看外部环境的两条线索：一是利率与汇率的方向，二是商品价格的波动。"
                "当两条线索同时收紧时，风险资产的估值往往先承压，随后才体现在盈利预期上。"
                "反过来，如果两条线索同时缓和，弹性方向通常会先修复。"
                "这里的关键不是预测单点，而是观察变化的方向和持续性。"
            ),
        },
        {
            "title": "分层节奏的参考框架",
            "content": (
                "再看节奏的分层框架：底仓、机动仓、观察仓分别对应不同的确定性。"
                "底仓要求现金流稳定、估值合理，承担的是组合的压舱石作用；"
                "机动仓要求产业催化明确、成交活跃，承担的是弹性来源；"
                "观察仓保留现金，承担的是应对不确定性的选择权。"
                "三者的比例不是固定不变的，而是随着外部线索的清晰度动态调整："
                "当利率与汇率的方向给出确定性拐点时，可以把观察仓逐步向机动仓转化；"
                "当波动放大、成交萎缩时，则应该反过来降低机动仓、提高现金比例。"
                "需要强调的是，任何框架都只是帮助理清思路的工具，不能替代对具体标的的研究，"
                "也不能保证结果，真正的决策仍然要结合自身的风险承受能力与资金期限来定。"
            ),
        },
        {
            "title": "后续需要盯住的变量",
            "content": (
                "最后是后续要盯住的变量：成交额能否持续放大、北向资金的流向是否稳定、"
                "以及关键利率水平是否出现趋势性变化。"
                "这三个变量决定了弹性方向能走多远，也决定了仓位框架要不要调整。"
            ),
        },
    ],
    "disclaimer": DEFAULT_DISCLAIMER,
}


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    out_dir = ROOT / "output" / "_visual_test"
    out_dir.mkdir(parents=True, exist_ok=True)

    segments = [""] + [s["content"] for s in SAMPLE["sections"]] + [SAMPLE["disclaimer"]]
    tts_cfg = cfg.get("tts", {})
    t0 = time.time()
    audio, durations, boundaries = synthesize_segments_with_timings(
        segments,
        tts_cfg.get("voice", "zh-CN-YunxiNeural"),
        tts_cfg.get("rate", "+0%"),
        out_dir / "voice.mp3",
    )
    if audio is None:
        log.error("TTS 失败，无法继续自检")
        return 2
    log.info(
        "TTS 完成：%d 段，时长=%s，词级时间轴条数=%s",
        len(durations),
        [round(d, 2) for d in durations],
        [len(b or []) for b in boundaries],
    )

    total_audio = audio_duration(audio)
    s = sum(durations) or 1.0
    scale = (total_audio / s) if total_audio > 1 else 1.0
    cal = [d * scale for d in durations]
    cal_b: list[list[dict]] = []
    for bl in boundaries:
        cal_b.append(
            [
                {
                    "start": float(b.get("start", 0.0)) * scale,
                    "end": float(b.get("end", 0.0)) * scale,
                    "text": b.get("text", ""),
                }
                for b in (bl or [])
            ]
        )
    while len(cal_b) < len(cal):
        cal_b.append([])

    fps = cfg.get("video", {}).get("fps", 30)
    states = render_animated_slides(
        SAMPLE, out_dir / "slides_anim", "12月20日", "自检", cal, cal_b
    )
    log.info(
        "渲染完成：%d 页画面，%d 张状态图，耗时=%.1fs",
        len(states),
        sum(len(im) for im, _ in states),
        time.time() - t0,
    )
    for i, (imgs, durs) in enumerate(states, 1):
        log.info("  第 %d 页：状态=%d 时长=%.2fs", i, len(imgs), sum(durs))

    out = build_video_with_effects(states, audio, out_dir / "final.mp4", fps=fps)
    vd = audio_duration(out)
    log.info(
        "成片完成：%s 大小=%.1fMB 时长=%.2fs（音频 %.2fs）总耗时=%.1fs",
        out,
        out.stat().st_size / 1e6,
        vd,
        total_audio,
        time.time() - t0,
    )
    if abs(vd - total_audio) > 1.5:
        log.error("音画时长偏差过大：视频 %.2fs vs 音频 %.2fs", vd, total_audio)
        return 3

    # 可选：上传 Release + 推送钉钉（仅当环境变量里有对应凭据，本地跑则跳过）
    link = ""
    try:
        from src.host import upload_to_release

        if os.environ.get("GITHUB_TOKEN") and os.environ.get("GITHUB_REPOSITORY"):
            link = upload_to_release(out, tag="visual-test-preview")
            log.info("预览视频下载链接：%s", link or "(上传失败)")
    except Exception as exc:  # noqa: BLE001
        log.warning("上传预览视频失败（不影响自检结果）：%s", exc)

    try:
        from src.notify import dingtalk_webhook

        hook = os.environ.get("DINGTALK_WEBHOOK", "")
        if hook:
            body = (
                f"### 视频动效自检成片\n\n"
                f"- 画面：{len(states)} 页 / {sum(len(i) for i, _ in states)} 张状态图\n"
                f"- 时长：{vd:.1f} 秒（配音 {total_audio:.1f} 秒）\n"
                f"- 词级时间轴：{[len(b or []) for b in boundaries]}\n"
                f"- 总耗时：{time.time() - t0:.0f} 秒\n"
            )
            if link:
                body += f"\n[点击下载 / 查看视频]({link})\n"
            ok = dingtalk_webhook(
                hook,
                os.environ.get("DINGTALK_SECRET", ""),
                "视频动效自检成片",
                body,
                os.environ.get("DINGTALK_KEYWORD") or "分析",
            )
            log.info("钉钉推送结果：%s", ok)
    except Exception as exc:  # noqa: BLE001
        log.warning("钉钉推送失败（不影响自检结果）：%s", exc)

    return 0


if __name__ == "__main__":
    sys.exit(main())
