"""通过 Temporam 官方 v3 API 读取临时邮箱验证码。

用途：DeepSeek 网页版在 GitHub Actions 机房 IP 下登录时，可能触发「验证账号」
邮箱验证码。本模块用 Temporam 官方 REST API 读取**用户自己注册控制的**临时邮箱
（默认 trgwhn@temporam.cn）里收到的验证码，供自动登录流程填入。

Temporam 官方就是为「wait for messages (OTP/verification)」设计的，提供
REST API / Skill / MCP 三种接入方式，这里用最轻的 REST API。

API 文档参考：
  https://github.com/temporam-lab/skills/blob/main/skills/temporam/SKILL.md
  Base URL: https://api.temporam.com   Paths: /v3/*
  Auth:     Authorization: Bearer <API_KEY>
  - GET /v3/emails?email=<addr>&limit=N   列出邮件（仅摘要）
  - GET /v3/emails/latest?email=<addr>    最新一封（含正文）
  - GET /v3/emails/{id}                   单封全文（content 字段含正文）
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone

log = logging.getLogger(__name__)

BASE = "https://api.temporam.com/v3"
DEFAULT_EMAIL = "trgwhn@temporam.cn"


class TempMailError(RuntimeError):
    pass


@dataclass
class MailItem:
    id: str
    from_email: str
    subject: str
    summary: str
    content: str = ""
    created_at: str = ""
    created_ts: float = 0.0


def _headers(api_key: str) -> dict:
    if not api_key:
        raise TempMailError("缺少 TEMPORAM_API_KEY（Temporam API key）")
    # Cloudflare 会拦截无 User-Agent 的请求（Error 1010），必须带浏览器 UA
    return {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }


def _get(path: str, api_key: str, params: dict | None = None, timeout: int = 30) -> dict:
    import requests

    url = f"{BASE}{path}"
    try:
        r = requests.get(url, headers=_headers(api_key), params=params, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        raise TempMailError(f"请求 Temporam 失败：{exc}") from exc

    if r.status_code == 404:
        return {}
    if r.status_code in (401, 403):
        raise TempMailError(f"Temporam API key 无效或无权限（HTTP {r.status_code}）：{r.text[:200]}")
    if r.status_code == 429:
        raise TempMailError("Temporam 请求过于频繁或被限流（HTTP 429）")
    if r.status_code >= 500:
        raise TempMailError(f"Temporam 服务暂时不可用（HTTP {r.status_code}）")
    try:
        data = r.json()
    except Exception as exc:  # noqa: BLE001
        raise TempMailError(f"Temporam 返回非 JSON：{r.text[:200]}") from exc
    if isinstance(data, dict) and "error" in data:
        raise TempMailError(f"Temporam 返回错误：{data['error']}")
    return data or {}


def _parse_ts(value: str) -> float:
    """把 '2026-12-18T14:30:00.000Z' / '+08:00' 解析成 unix 秒。"""
    if not value:
        return 0.0
    try:
        s = value.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:  # noqa: BLE001
        return 0.0


def _to_item(it: dict) -> MailItem:
    return MailItem(
        id=str(it.get("uuid") or it.get("id") or ""),
        from_email=it.get("from_email", "") or "",
        subject=it.get("subject", "") or "",
        summary=it.get("summary", "") or "",
        content=it.get("content", "") or "",
        created_at=it.get("created_at", "") or "",
        created_ts=_parse_ts(it.get("created_at", "")),
    )


def list_emails(email: str, api_key: str, limit: int = 10) -> list[MailItem]:
    """列出某收件地址的邮件（新→旧）。邮件按地址归属，不需要预先注册地址。"""
    data = _get("/emails", api_key, {"email": email, "limit": limit})
    return [_to_item(it) for it in (data.get("data") or [])]


def get_email(email_id: str, api_key: str) -> MailItem:
    """读取单封邮件全文（content 字段）。"""
    if not email_id:
        raise TempMailError("缺少邮件 id")
    data = _get(f"/emails/{email_id}", api_key)
    it = data.get("data") or {}
    return _to_item(it)


def get_latest(email: str, api_key: str) -> MailItem | None:
    data = _get("/emails/latest", api_key, {"email": email})
    it = data.get("data") or {}
    return _to_item(it) if it else None


def extract_code(text: str) -> str:
    """从邮件文本里提取验证码：优先带「验证码/code」上下文，其次纯 6 位数字。"""
    if not text:
        return ""
    plain = re.sub(r"<[^>]+>", " ", text)
    plain = plain.replace("&nbsp;", " ").replace("&amp;", "&")

    # 1) 明确标注验证码的数字（4~8 位）
    m = re.search(r"(?:验证码|校验码|code|Code|CODE|ONE.?TIME)[^0-9]{0,24}(\d{4,8})", plain)
    if m:
        return m.group(1)
    # 2) DeepSeek 常见 6 位纯数字
    m = re.search(r"\b(\d{6})\b", plain)
    if m:
        return m.group(1)
    # 3) 兜底：4~8 位纯数字
    m = re.search(r"\b(\d{4,8})\b", plain)
    return m.group(1) if m else ""


def wait_for_code(
    email: str,
    api_key: str,
    timeout: int = 120,
    poll: float = 3.0,
    sender_hint: str = "deepseek",
    after_ts: float = 0.0,
) -> str:
    """轮询邮箱直到拿到验证码。

    after_ts: 只接受该时间之后收到的邮件（unix 秒），避免读到上一次的旧验证码。
    返回验证码字符串；超时抛 TempMailError。
    """
    deadline = time.time() + timeout
    seen: set[str] = set()
    last_err = ""

    while time.time() < deadline:
        try:
            items = list_emails(email, api_key, limit=10)
            # 只认 after_ts 之后的新邮件；按时间倒序优先处理最新的
            candidates = [
                it for it in items
                if it.created_ts >= after_ts - 3 and it.id not in seen
            ]
            for it in candidates:
                seen.add(it.id)
                # 发件人提示：能匹配就优先；匹配不到也别错过（DeepSeek 发件地址可能变化）
                blob = f"{it.from_email} {it.subject} {it.summary}".lower()
                matched = (not sender_hint) or (sender_hint.lower() in blob)

                code = extract_code(it.summary)
                if not code:
                    try:
                        full = get_email(it.id, api_key)
                        code = extract_code(full.content) or extract_code(full.summary)
                    except TempMailError as exc:  # noqa: BLE001
                        last_err = str(exc)

                if code:
                    log.info(
                        "从 Temporam 邮箱 %s 读到验证码（发件人=%s，匹配=%s，主题=%s）",
                        email, it.from_email, matched, it.subject[:40],
                    )
                    return code
        except TempMailError as exc:  # noqa: BLE001
            last_err = str(exc)
            log.warning("读取 Temporam 邮箱失败，稍后重试：%s", exc)

        time.sleep(poll)

    raise TempMailError(
        f"等待邮箱验证码超时（{timeout}s，邮箱={email}）"
        + (f"，最后一次错误：{last_err}" if last_err else "")
    )


if __name__ == "__main__":
    import os
    import sys

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    key = os.environ.get("TEMPORAM_API_KEY", "")
    addr = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("TEMPORAM_EMAIL", DEFAULT_EMAIL)
    if not key:
        print("请设置环境变量 TEMPORAM_API_KEY")
        sys.exit(1)
    mode = sys.argv[2] if len(sys.argv) > 2 else "list"
    if mode == "list":
        for m in list_emails(addr, key, limit=10):
            print(f"{m.created_at} | {m.from_email} | {m.subject} | code={extract_code(m.summary)}")
    elif mode == "wait":
        print("验证码：" + wait_for_code(addr, key, timeout=120))
    else:
        print("用法：TEMPORAM_API_KEY=xxx python -m src.temp_mail [email] [list|wait]")
