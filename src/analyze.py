"""调用大模型生成口播稿。

支持 provider 级联（providers 列表，按顺序尝试，前一个失败自动换下一个）：
  api          OpenAI 兼容接口（AMD 网关等），不看出口 IP 类型
  deepseek_web Playwright 驱动 DeepSeek 网页版（免费 + 自带联网搜索）

推荐配置：providers: [deepseek_web, api]
  —— 网页版能用就用（免费联网），被风控/超时/登录失效时自动退回 API，保证不断更。
"""
from __future__ import annotations

import json
import logging
import re

from src.llm import LLMClient, LLMError
from src.prompts import SYSTEM_PROMPT, build_user_prompt

log = logging.getLogger(__name__)


def _extract_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end != -1:
        text = text[start : end + 1]
    return json.loads(text)


def _ask_api(cfg: dict, messages: list[dict]) -> str:
    client = LLMClient(cfg)
    return client.chat(
        messages,
        temperature=cfg.get("temperature", 0.7),
        max_tokens=cfg.get("max_tokens", 3000),
        extra_body=cfg.get("extra_body"),
        plugins=cfg.get("plugins"),
    )


def _ask_web(cfg: dict, messages: list[dict]) -> str:
    from src.deepseek_web import DeepSeekWeb

    # 网页版没有 system 角色，把系统提示拼进 user 消息
    sys_part = "\n".join(m["content"] for m in messages if m["role"] == "system")
    user_part = "\n".join(m["content"] for m in messages if m["role"] == "user")
    prompt = f"{sys_part}\n\n---\n\n{user_part}"

    web_cfg = cfg.get("deepseek_web") or {}
    web = DeepSeekWeb(web_cfg)
    return web.ask(prompt, web_search=web_cfg.get("web_search", True))


def _providers(cfg: dict) -> list[str]:
    provs = cfg.get("providers")
    if provs:
        return list(provs)
    return [cfg.get("provider", "api")]


# 出现这些关键词，说明是登录态问题（而不是模型/网络临时抖动）
LOGIN_FAIL_HINTS = (
    "登录态",
    "登录",
    "login",
    "sign_in",
    "signin",
    "验证码",
    "captcha",
    "账号异常",
    "未登录",
    "输入框",  # 登录页 DOM 变了，找不到输入框
)


def is_login_failure(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(k.lower() in msg for k in LOGIN_FAIL_HINTS)


def _run_one(provider: str, cfg: dict, messages: list[dict]) -> dict:
    ask = _ask_web if provider == "deepseek_web" else _ask_api

    last_exc: Exception | None = None
    msgs = list(messages)
    for attempt in range(1, 3):  # JSON 解析失败最多再来一次
        content = ask(cfg, msgs)
        try:
            return _extract_json(content)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            log.warning("[%s] 第 %d 次 JSON 解析失败：%s", provider, attempt, exc)
            if attempt == 1:
                msgs = messages + [
                    {"role": "assistant", "content": content},
                    {
                        "role": "user",
                        "content": "你刚才的输出不是合法 JSON。请只输出一个 JSON 对象，不要任何解释文字，不要 markdown 代码块。",
                    },
                ]
    raise LLMError(f"[{provider}] JSON 解析两次均失败：{last_exc}")


def analyze(
    slot: str,
    mode: str,
    date_str: str,
    weekday: str,
    data: dict | None,
    cfg: dict,
    on_error=None,
) -> dict:
    """生成口播稿 JSON。

    on_error(provider, exc) 可选回调：某个 provider 失败时立即通知调用方
    （main 用它做「DeepSeek 登录失败 → 企业微信告警」的容错）。
    """
    providers = _providers(cfg)
    log.info("LLM providers（按顺序尝试）: %s", providers)

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": build_user_prompt(slot, mode, date_str, weekday, data)},
    ]

    result = None
    errors: list[str] = []

    for provider in providers:
        try:
            result = _run_one(provider, cfg, messages)
            log.info("provider %s 成功", provider)
            break
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{provider}: {exc}")
            log.warning("provider %s 失败：%s，尝试下一个", provider, exc)
            if on_error is not None:
                try:
                    on_error(provider, exc)
                except Exception as cb_exc:  # noqa: BLE001
                    log.warning("失败回调异常：%s", cb_exc)

    if result is None:
        raise LLMError("所有 provider 均失败：" + " | ".join(errors))

    result.setdefault("highlights", [])
    result.setdefault(
        "disclaimer",
        "以上内容仅为公开市场信息梳理与知识分享，不构成任何投资建议。市场有风险，投资需谨慎。",
    )
    return result
