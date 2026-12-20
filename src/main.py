"""主流程：判定时段 → 联网大模型写稿 → 合规清洗 → TTS → 出片 → 推送钉钉（唯一主通道）。"""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import sys
import time
from datetime import timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.analyze import analyze, is_login_failure  # noqa: E402
from src.host import upload_to_release  # noqa: E402
from src.llm import LLMError  # noqa: E402
# 行情抓取已停用：模型自带联网搜索，自己检索实时行情（更全更新）。
# src/market.py 保留不删，将来若需本地快照可重新启用。
from src.notify import notify_all  # noqa: E402
from src.render_video import (  # noqa: E402
    audio_duration,
    build_video,
    build_video_with_effects,
    build_video_with_timings,
    render_animated_slides,
    render_slides,
)
from src.sanitize import is_clean, sanitize_payload  # noqa: E402
from src.slot import (  # noqa: E402
    detect_mode,
    detect_slot,
    now_bj,
    slot_label,
    weekday_cn,
)
from src.tts import synthesize, synthesize_segments, synthesize_segments_with_timings  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("main")


def load_cfg() -> dict:
    with (ROOT / "config.yaml").open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--slot", choices=["morning", "noon", "evening"], default=None)
    parser.add_argument("--mode", choices=["trading", "weekend"], default=None)
    parser.add_argument("--no-notify", action="store_true")
    args = parser.parse_args()

    cfg = load_cfg()
    env = dict(os.environ)

    dt = now_bj()
    slot = args.slot or detect_slot(dt)
    # 晚报 23:00 触发，GitHub cron 偶发延迟跨过午夜时把日期/星期回退到计划当天，
    # 避免 release tag 与标题日期错成次日（slot 由 workflow 按 cron 反推，不受影响）
    if slot == "evening" and dt.hour < 6:
        dt = dt - timedelta(days=1)
        log.info("晚报跨零点运行，日期回退到计划当天：%s", dt.strftime("%Y-%m-%d"))
    date_str = dt.strftime("%Y-%m-%d")
    mode = args.mode or detect_mode(dt)
    label = slot_label(slot, mode)
    log.info("时段：%s（%s），日期：%s", label, mode, date_str)

    # 定时触发时加一点随机延迟，避免每天整点分秒不差，看起来更像人工
    jitter = int(cfg.get("runtime", {}).get("startup_jitter_seconds", 0))
    if jitter > 0 and os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        wait = random.randint(0, jitter)
        log.info("随机延迟 %d 秒后开始", wait)
        time.sleep(wait)

    out_dir = ROOT / "output" / f"{date_str}_{slot}"
    out_dir.mkdir(parents=True, exist_ok=True)

    # ---------- 1) 行情抓取已停用 ----------
    # 早先的注释是「网关不支持联网搜索，必须自己取数」，现在链路走 DeepSeek 网页版并强制开启
    # 「联网搜索 + 深度思考」，模型自己检索实时行情更全更新；本地快照其实早已不再注入提示词
    # （见 src/prompts.py build_user_prompt），东财接口还经常 502/超时白等约 70 秒，故直接跳过。
    data = None

    # ---------- 2) 大模型写稿 ----------
    llm_cfg = {
        **cfg.get("llm", {}),
        "api_key": env.get("LLM_API_KEY", ""),
        "base_url": env.get("LLM_BASE_URL") or "https://developer.amd.com.cn/radeon/api/v1",
        "models": cfg.get("llm", {}).get("models") or ["DeepSeek-V4.1-Flash", "Hy4-flash"],
        "deepseek_web": {
            **(cfg.get("deepseek_web", {}) or {}),
            "email": env.get("DEEPSEEK_EMAIL", ""),
            "password": env.get("DEEPSEEK_PASSWORD", ""),
            "force_login": env.get("DEEPSEEK_FORCE_LOGIN", "") == "1",
        },
    }
    providers = llm_cfg.get("providers") or [llm_cfg.get("provider", "api")]
    if "api" in providers and not llm_cfg["api_key"]:
        log.error("provider 列表包含 api，但缺少 LLM_API_KEY")
        return 1

    # ---- 容错：DeepSeek 网页版登录失败/调用失败时，立刻通过钉钉告警 ----
    notify_on = not args.no_notify

    def _alert(title: str, lines: list[str], force_dingtalk: bool = False) -> None:
        if not notify_on:
            log.warning("（已禁用推送）告警：%s %s", title, " | ".join(lines))
            return
        try:
            r = notify_all(env, title, lines, force_dingtalk=force_dingtalk)
            log.info("告警推送结果：%s", r)
        except Exception as alert_exc:  # noqa: BLE001
            log.error("告警推送异常：%s", alert_exc)

    def _on_provider_error(provider: str, exc: Exception) -> None:
        if provider != "deepseek_web":
            return
        reason = str(exc)[:300]
        if is_login_failure(exc):
            log.warning("DeepSeek 网页版登录失败，走告警 + 回退：%s", reason)
            _alert(
                f"⚠️ DeepSeek 网页版登录失败 · {date_str}",
                [
                    f"时段：{label}",
                    f"原因：{reason}",
                    "处理：已自动回退到备用 API 继续生成，本次内容不受影响。",
                    "你需要做的：在能开浏览器的电脑上执行 `python -m src.export_state` 登录后导出登录态，",
                    "把打印出的 base64 更新到仓库 Secret `DEEPSEEK_STATE_B64`（这一步能跳过验证码）。",
                    "本告警通过钉钉主通道推送。",
                ],
                force_dingtalk=True,
            )
        else:
            _alert(
                f"⚠️ DeepSeek 网页版调用失败（已自动回退）· {date_str}",
                [
                    f"时段：{label}",
                    f"原因：{reason}",
                    "处理：已自动回退到备用 API 继续生成，本次内容不受影响。",
                    "本告警通过钉钉主通道推送。",
                ],
                force_dingtalk=True,
            )

    try:
        payload = analyze(
            slot, mode, date_str, weekday_cn(dt), data, llm_cfg, on_error=_on_provider_error
        )
    except LLMError as exc:
        log.error("全部 provider 均失败：%s", exc)
        _alert(
            f"❌ 本期内容生成失败 · {date_str}",
            [f"时段：{label}", f"原因：{str(exc)[:300]}", "处理：本期没有视频，请检查密钥/网络/额度后手动重跑 workflow。"],
        )
        return 3

    (out_dir / "script_raw.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # ---------- 2) 合规清洗 ----------
    clean, changes = sanitize_payload(payload)
    (out_dir / "compliance_report.json").write_text(
        json.dumps(
            {
                "date": date_str,
                "slot": slot,
                "label": label,
                "answer_provider": payload.get("answer_provider", "unknown"),
                "answer_source": payload.get("answer_source", "unknown"),
                "answer_chars": payload.get("answer_chars", 0),
                "count": len(changes),
                "changes": changes,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    if changes:
        log.warning("合规清洗改动了 %d 处，详见 compliance_report.json", len(changes))
    if not is_clean(clean):
        log.error("清洗后仍有残留风险，终止")
        _alert(
            f"❌ 内容合规复检未通过 · {date_str}",
            [f"时段：{label}", "处理：本期未出片，请查看 compliance_report.json 后手动处理。"],
        )
        return 2

    payload = clean
    (out_dir / "script.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 人读版文案（方便你直接复制做抖音标题/简介）
    brief_lines = [
        f"# {label} · {date_str}",
        "",
        f"**标题**：{payload.get('headline', '')}",
        "",
        (
            f"**回答来源**：{payload.get('answer_provider', 'unknown')} "
            f"({payload.get('answer_source', 'unknown')}) · "
            f"{payload.get('answer_chars', 0)} 字"
        ),
        "",
    ]
    if payload.get("highlights"):
        brief_lines.append("**要点**：")
        brief_lines += [f"- {h}" for h in payload["highlights"]]
        brief_lines.append("")
    for i, sec in enumerate(payload.get("sections", []), 1):
        brief_lines += [f"## {i}. {sec.get('title', '')}", "", sec.get("content", ""), ""]
    if payload.get("disclaimer"):
        brief_lines += ["---", "", payload["disclaimer"], ""]
    (out_dir / "brief.md").write_text("\n".join(brief_lines), encoding="utf-8")

    # ---------- 3) TTS + 4) 出片（任何一步炸了都要告警，不能静默失败） ----------
    try:
        audio = None
        durations: list[float] = []
        boundaries: list[list[dict]] = []
        tts_cfg = cfg.get("tts", {})
        # 音画严格对齐：每段音频对应一张幻灯片。
        # 顺序：封面 → sections → 免责声明（与 render_animated_slides 一致）。
        # 封面页不朗读标题（标题带括号、朗读听起来怪且重复）；封面段传空串 → 短静音。
        segments = (
            [""]
            + [s.get("content", "") for s in payload.get("sections", [])]
            + [payload.get("disclaimer", "")]
        )
        expected = 2 + len(payload.get("sections", []))
        if len(segments) != expected:
            log.warning("段落数(%d)与画面数(%d)不一致，按画面数截断/补齐",
                        len(segments), expected)
            segments = (segments + [""] * expected)[:expected]
        if tts_cfg.get("enabled", True):
            audio_path = out_dir / "voice.mp3"
            audio, durations, boundaries = synthesize_segments_with_timings(
                segments,
                tts_cfg.get("voice", "zh-CN-YunxiNeural"),
                tts_cfg.get("rate", "+0%"),
                audio_path,
            )
            if audio is not None:
                log.info("分段语音合成完成（%d 段）", len(durations))

        fps = cfg["video"].get("fps", 30)
        effects_on = bool(cfg.get("video", {}).get("effects", True))
        video_path = None
        if audio is not None and durations:
            if effects_on:
                try:
                    total_audio = audio_duration(audio)
                    s = sum(durations) or 1.0
                    scale = (total_audio / s) if total_audio > 1 else 1.0
                    cal_durations = [d * scale for d in durations]
                    cal_bounds: list[list[dict]] = []
                    for bl in boundaries:
                        cal_bounds.append(
                            [
                                {
                                    "start": float(b.get("start", 0.0)) * scale,
                                    "end": float(b.get("end", 0.0)) * scale,
                                    "text": b.get("text", ""),
                                }
                                for b in (bl or [])
                            ]
                        )
                    while len(cal_bounds) < len(cal_durations):
                        cal_bounds.append([])
                    slide_states = render_animated_slides(
                        payload, out_dir / "slides_anim", date_str, label,
                        cal_durations, cal_bounds,
                    )
                    video_path = build_video_with_effects(
                        slide_states, audio, out_dir / "final.mp4", fps=fps,
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning("动效版出片失败，回退静态分段版：%s", exc)
                    video_path = None
            if video_path is None:
                slides = render_slides(payload, out_dir / "slides", date_str, label)
                video_path = build_video_with_timings(
                    slides, audio, durations, out_dir / "final.mp4", fps=fps,
                )
        else:
            # 降级路径：TTS 失败则用平均时长出无声视频（保底出片）
            log.warning("分段 TTS 不可用，降级为平均时长的无声视频")
            slides = render_slides(payload, out_dir / "slides", date_str, label)
            video_path = build_video(
                slides, None, out_dir / "final.mp4",
                fps=fps,
                base_seconds=cfg["video"].get("slide_seconds", 5),
            )
        log.info("视频生成完成：%s", video_path)
    except Exception as exc:  # noqa: BLE001
        log.exception("出片失败")
        _alert(
            f"❌ 视频合成失败 · {date_str}",
            [f"时段：{label}", f"原因：{str(exc)[:300]}", "处理：文案已生成但没出片，请查看 Actions 日志。"],
        )
        return 4

    # ---------- 5) 上传拿下载链接（可选，失败不影响推送） ----------
    video_url = ""
    if cfg.get("host", {}).get("github_release", True):
        try:
            video_url = upload_to_release(video_path, tag=f"{date_str}-{slot}")
            if video_url:
                log.info("下载链接：%s", video_url)
        except Exception as exc:  # noqa: BLE001
            log.warning("上传 release 异常（不影响推送）：%s", exc)

    # ---------- 6) 推送 ----------
    if args.no_notify:
        log.info("跳过推送")
        return 0

    title = f"{label} · {date_str}"
    lines = [
        f"【{payload.get('headline', '')}】",
        f"来源：{payload.get('answer_provider', 'unknown')} / {payload.get('answer_source', 'unknown')}",
    ]
    for sec in payload.get("sections", [])[:2]:
        lines.append(f"· {sec.get('title', '')}：{sec.get('content', '')[:60]}…")
    lines.append("")
    lines.append("完整视频见下方附件或链接。")

    try:
        results = notify_all(
            env,
            title,
            lines,
            video_path=video_path,
            video_url=video_url,
            docs=[
                out_dir / "brief.md",
                out_dir / "script.json",
                out_dir / "compliance_report.json",
            ],
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("推送异常")
        results = {"notify_error": False, "error": str(exc)[:200]}
    (out_dir / "notify_result.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log.info("推送结果：%s", results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
