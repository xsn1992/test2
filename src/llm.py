"""带重试与模型回退的 LLM 客户端。

免费网关常见的三类故障，这里都兜住了：
  1. 限速 429 / 网关 5xx   → 指数退避重试，尊重 Retry-After
  2. 断流（连接被重置/超时/空回复）→ 重试，失败则换下一个模型
  3. 模型返回非 JSON      → 由上层做修复重试，或开启 response-healing 插件
"""
from __future__ import annotations

import logging
import random
import time

import requests

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(self, cfg: dict):
        self.api_key = cfg["api_key"]
        self.base_url = cfg["base_url"].rstrip("/")
        self.models: list[str] = cfg.get("models") or [cfg.get("model", "DeepSeek-V4.1-Flash")]
        self.timeout = int(cfg.get("timeout", 180))
        self.max_retries = int(cfg.get("max_retries", 4))
        self.base_wait = float(cfg.get("base_wait", 3))
        self.max_wait = float(cfg.get("max_wait", 60))
        self.url = f"{self.base_url}/chat/completions"
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    # ---------- 等待策略 ----------
    def _wait_time(self, attempt: int, resp=None) -> float:
        if resp is not None:
            ra = resp.headers.get("Retry-After")
            if ra and ra.isdigit():
                return min(float(ra), self.max_wait)
        wait = min(self.base_wait * (2 ** (attempt - 1)), self.max_wait)
        return wait + random.uniform(0, 1.5)

    # ---------- 主方法 ----------
    def chat(
        self,
        messages: list[dict],
        *,
        temperature: float = 0.7,
        max_tokens: int = 3000,
        extra_body: dict | None = None,
        plugins: list[dict] | None = None,
    ) -> str:
        last_err = ""

        for model in self.models:
            for attempt in range(1, self.max_retries + 1):
                payload: dict = {
                    "model": model,
                    "messages": messages,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                }
                if extra_body:
                    payload.update(extra_body)
                if plugins:
                    payload["plugins"] = plugins

                try:
                    r = requests.post(
                        self.url, json=payload, headers=self.headers, timeout=self.timeout
                    )
                except (requests.Timeout, requests.ConnectionError) as exc:
                    last_err = f"{model} 网络异常: {exc}"
                    wait = self._wait_time(attempt)
                    log.warning("%s，%.1fs 后重试（%d/%d）", last_err, wait, attempt, self.max_retries)
                    time.sleep(wait)
                    continue
                except Exception as exc:  # noqa: BLE001
                    last_err = f"{model} 请求异常: {exc}"
                    time.sleep(self._wait_time(attempt))
                    continue

                # 限流 / 网关错误 → 退避重试
                if r.status_code in (429, 500, 502, 503, 504, 529):
                    wait = self._wait_time(attempt, r)
                    last_err = f"{model} HTTP {r.status_code}"
                    log.warning("%s，%.1fs 后重试（%d/%d）", last_err, wait, attempt, self.max_retries)
                    time.sleep(wait)
                    continue

                # 4xx（除 429）→ 这个模型不可用，换下一个
                if r.status_code >= 400:
                    last_err = f"{model} HTTP {r.status_code}: {r.text[:200]}"
                    log.warning("%s，切换下一个模型", last_err)
                    break

                try:
                    data = r.json()
                    content = data["choices"][0]["message"]["content"]
                except Exception as exc:  # noqa: BLE001
                    last_err = f"{model} 响应解析失败: {exc}"
                    log.warning("%s，重试", last_err)
                    time.sleep(self._wait_time(attempt))
                    continue

                # 断流常见表现：content 为空 / 只有空白
                if not content or not content.strip():
                    last_err = f"{model} 返回空内容（疑似断流）"
                    log.warning("%s，重试", last_err)
                    time.sleep(self._wait_time(attempt))
                    continue

                return content

        raise LLMError(f"所有模型均失败：{last_err}")
