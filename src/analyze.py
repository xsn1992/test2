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


def _repair_json_literals(s: str) -> str:
    """修复 DeepSeek 网页版输出里「字符串值中间夹裸换行/控制字符」的问题。

    网页版用 inner_text 取回的是渲染后的文本，JSON 字符串值里的 \\n 会被
    还原成真实换行，导致 json.loads 报 Expecting ',' delimiter。
    这里做字符级扫描：只在双引号内部、且未被反斜杠转义时，把裸控制字符
    转成合法转义序列；同时把中文引号等易混字符留在原处不动。
    """
    out: list[str] = []
    in_str = False
    escaped = False
    for ch in s:
        if in_str:
            if escaped:
                out.append(ch)
                escaped = False
                continue
            if ch == "\\":
                out.append(ch)
                escaped = True
                continue
            if ch == '"':
                out.append(ch)
                in_str = False
                continue
            if ch == "\n":
                out.append("\\n")
                continue
            if ch == "\r":
                out.append("\\r")
                continue
            if ch == "\t":
                out.append("\\t")
                continue
            if ord(ch) < 0x20:  # 其它控制字符
                out.append(" ")
                continue
            out.append(ch)
        else:
            out.append(ch)
            if ch == '"':
                in_str = True
    return "".join(out)


def _extract_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end != -1:
        text = text[start : end + 1]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # 网页版 inner_text 会把字符串值里的转义换行还原成真实换行，先修复再解析
        repaired = _repair_json_literals(text)
        return json.loads(repaired)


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


def _normalize(obj: dict) -> dict:
    """把模型返回的 JSON 规整成固定结构，避免缺字段/类型不对把渲染层搞崩。"""
    if not isinstance(obj, dict):
        raise ValueError("顶层不是 JSON 对象")
    headline = str(obj.get("headline") or "").strip()
    cover = str(obj.get("cover_title") or headline or "").strip()

    hl = obj.get("highlights") or []
    if isinstance(hl, str):
        hl = [hl]
    highlights = [str(x).strip() for x in hl if str(x).strip()][:3]

    sections: list[dict] = []
    raw_sections = obj.get("sections") or []
    if isinstance(raw_sections, list):
        for s in raw_sections:
            if not isinstance(s, dict):
                continue
            title = str(s.get("title") or "").strip()
            content = str(s.get("content") or "").strip()
            if content:
                sections.append({"title": title or "复盘", "content": content})

    # 兼容网页版 DeepSeek 的常见输出：不写 sections，而是给一整段 script 长稿
    # （它联网后更倾向输出流畅口播稿，质量反而更好）。按空行切成多段。
    if not sections:
        script = obj.get("script") or obj.get("content") or ""
        if isinstance(script, list):
            script = "\n".join(str(x) for x in script)
        script = str(script).strip()
        if script:
            parts = [p.strip() for p in re.split(r"\n\s*\n", script) if p.strip()]
            for i, part in enumerate(parts):
                # 小标题：优先用 highlights 里的短句（清洗掉括号/半截词），否则用该段首句
                if i < len(highlights):
                    title = _clean_title(highlights[i], 14)
                else:
                    title = _clean_title(re.split(r"[。！？\n]", part)[0], 14)
                sections.append({"title": title or f"观点{i + 1}", "content": part})
    if not sections:
        raise ValueError("sections 为空或格式不对")

    return {
        "headline": headline or "今日市场复盘",
        "cover_title": cover or "市场复盘",
        "highlights": highlights,
        "sections": sections,
        "disclaimer": str(obj.get("disclaimer") or "").strip(),
    }


def _clean_speech(text: str) -> str:
    """清理 DeepSeek 联网搜索留下的引用角标与孤立的数字/符号残留。

    实测残留有三种：
      1) "- 1 - 3" 连续引用角标；
      2) 句尾的 ".-" / "。" 后跟单个横杠（如「…小幅收高.-」）；
      3) 独占一行的孤立数字（如「49」）或单个横杠——这是引用角标被拆行后的残渣。
    """
    # 1) 连续引用角标 "- 1 - 3 - 5"
    text = re.sub(r"(?:\s*[-—–]\s*\d+\s*){2,}", "", text)
    text = re.sub(r"\[\d+\]", "", text)  # [1]
    text = re.sub(r"[¹²³⁴⁵⁶⁷⁸⁹⁰]+", "", text)  # 上标角标
    # 2) 句尾/标点后紧跟的孤立横杠（.- / 。- / ，- 等），以及句尾连着的小横杠
    text = re.sub(r"([。！？，、；：])\s*[-—–]\s*(?=\n|$)", r"\1", text)
    text = re.sub(r"\s*[-—–]\s*(?=\n|$)", "", text)
    # 3) 独占一行的孤立数字（1～3 位，常见引用序号残渣，如「49」）或单个横杠。
    #    只删行内容、保留该行换行（变成空行），避免把上下两段粘连成一段。
    text = re.sub(r"(?m)^\s*\d{1,3}\s*$", "", text)
    text = re.sub(r"(?m)^\s*[-—–]\s*\d{0,3}\s*$", "", text)
    # 4) 清理因此产生的多余空行和行尾空白/重复标点
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"([。！？])\1+", r"\1", text)  # 重复句号
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _clean_title(s: str, limit: int = 14) -> str:
    """生成干净的标题：去掉括号/引号/序号等杂符，按完整词截断，不带半截括号。"""
    s = s.strip()
    # 去掉各种括号及其内容（含半截括号，如「分层仓位参考框架（个」）
    s = re.sub(r"[（(][^）)]*[）)]?", "", s)
    s = re.sub(r"[）)](?=[^\u4e00-\u9fff]|$)", "", s)
    # 去掉引号、书名号、方括号、序号、markdown 符号（去掉冒号，下面用作分隔符）
    s = re.sub(r"[""''「」『』《》【】#*]", "", s)
    s = s.replace("[", "").replace("]", "")
    s = re.sub(r"^\d+[.、,，]\s*", "", s)
    s = s.strip(" 。！？，、；：")
    # 按完整短句截断：优先在逗号/顿号/冒号处断，避免切出半句话或把两句拼一起
    cut = re.split(r"[，,、；;：:]", s)[0].strip()
    if not cut:
        cut = s
    if len(cut) > limit:
        cut = cut[:limit].rstrip(" 。！？，、；：")
    return cut or "市场观察"


def _plain_text_to_result(text: str) -> dict:
    """把纯文本口播稿转成视频渲染所需结构（新版提示词不再要求 JSON）。"""
    text = _clean_speech(text)
    text = re.sub(r"^```(?:markdown|text)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text).strip()
    # 按空行切段；随后统一做「超长段落再切分」与「过短标题段合并」，
    # 保证每张幻灯片停留时长均匀，避免某段几百字导致画面停 2 分钟。
    raw_parts = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    MAX_CHARS = 160  # 单段上限：约 30～40 秒口播，画面切换节奏舒适

    def _split_long(para: str) -> list[str]:
        if len(para) <= MAX_CHARS:
            return [para]
        sents = [s.strip() for s in re.split(r"(?<=[。！？])", para) if s.strip()]
        out: list[str] = []
        buf = ""
        for s in sents:
            # 单句就超长（模型没断句）：按长度硬切
            if len(s) > MAX_CHARS:
                if buf:
                    out.append(buf)
                    buf = ""
                for k in range(0, len(s), MAX_CHARS):
                    out.append(s[k:k + MAX_CHARS])
                continue
            if len(buf) + len(s) > MAX_CHARS and buf:
                out.append(buf)
                buf = s
            else:
                buf += s
        if buf:
            out.append(buf)
        return out

    parts: list[str] = []
    for para in raw_parts:
        parts.extend(_split_long(para))

    # 合并过短的独立标题段（如「分层仓位参考框架（个人操作参考，非推荐）」）到下一段，
    # 避免出现只有标题、没有实质内容的空洞画面。
    merged: list[str] = []
    for p in parts:
        # 模型自己写的免责句不单独成段（底部已有固定免责，避免重复画面）
        if "仅为系统个人操作建议" in p or ("不构成任何投资建议" in p and len(p) <= 40):
            continue
        if len(p) <= 20 and merged:
            merged[-1] = merged[-1] + " " + p
        else:
            merged.append(p)
    parts = merged
    if not parts:
        raise ValueError("纯文本为空")

    headline = _clean_title(re.split(r"[。！？\n]", parts[0])[0], 16) or "今日市场复盘"
    highlights = [_clean_title(re.split(r"[。！？]", p)[0], 14) for p in parts[:3]]
    sections = []
    for i, p in enumerate(parts):
        title = (highlights[i] if i < len(highlights) else "")
        if not title:
            title = _clean_title(p, 12) or f"观点{i + 1}"
        sections.append({"title": title, "content": p})
    return {
        "headline": headline,
        "cover_title": headline,
        "highlights": highlights,
        "sections": sections,
        "disclaimer": "仅为系统个人操作建议，不构成任何投资建议。以上内容仅为公开市场信息梳理与知识分享，市场有风险，投资需谨慎。",
    }


def _parse_response(content: str) -> dict:
    """统一解析：优先按 JSON；失败则当纯文本口播稿处理。"""
    try:
        return _normalize(_extract_json(content))
    except Exception:  # noqa: BLE001
        log.info("未识别到 JSON，按纯文本口播稿处理（%d 字）", len(content))
        return _plain_text_to_result(content)


def _run_one(provider: str, cfg: dict, messages: list[dict]) -> dict:
    ask = _ask_web if provider == "deepseek_web" else _ask_api

    last_exc: Exception | None = None
    for attempt in range(1, 3):
        content = ask(cfg, messages)
        try:
            result = _parse_response(content)
            # 明确标记回答来源，避免以后把网页回答和 API 回退回答混在一起。
            result["answer_provider"] = provider
            result["answer_source"] = "web_page" if provider == "deepseek_web" else "api"
            result["answer_chars"] = len(content)
            log.info("[%s] 解析成功：%d 段，headline=%s，来源=%s，字数=%d",
                     provider, len(result["sections"]), result["headline"][:20],
                     result["answer_source"], result["answer_chars"])
            return result
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            log.warning("[%s] 第 %d 次解析失败：%s", provider, attempt, exc)
            log.warning("[%s] 原始回答片段：%s", provider, content[:600].replace("\n", "\\n"))
    raise LLMError(f"[{provider}] 解析两次均失败：{last_exc}")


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
    result.setdefault("answer_provider", "unknown")
    result.setdefault("answer_source", "unknown")
    result.setdefault("answer_chars", 0)
    result.setdefault(
        "disclaimer",
        "以上内容仅为公开市场信息梳理与知识分享，不构成任何投资建议。市场有风险，投资需谨慎。",
    )
    return result
